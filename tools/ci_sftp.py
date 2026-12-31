"""Exercise the production OpenSSH client against a disposable, loopback-only CI server."""

import os
import pwd
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from calllog.__main__ import SAMPLE, SAMPLE_CMR
from calllog.collector import Scan, SftpSource, scan
from calllog.store import connection, initialize

SSHD = "/usr/sbin/sshd"


def configure(root, port):
    user = pwd.getpwuid(os.getuid()).pw_name
    for key in ("host", "client"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", root / key], check=True
        )
    host_key = (root / "host.pub").read_text().strip()
    (root / "known_hosts").write_text(f"[127.0.0.1]:{port} {host_key}\n")
    (root / "server.conf").write_text(f"""\
HostKey {root}/host
AllowUsers {user}
AuthorizedKeysFile {root}/client.pub
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitUserRC no
PermitTTY no
DisableForwarding yes
Subsystem sftp internal-sftp
ForceCommand internal-sftp -R
LogLevel ERROR
""")
    (root / "client.conf").write_text(f"""\
Host ci-archive
    HostName 127.0.0.1
    Port {port}
    User {user}
    IdentityFile {root}/client
    IdentitiesOnly yes
    IdentityAgent none
    UserKnownHostsFile {root}/known_hosts
    GlobalKnownHostsFile none
    StrictHostKeyChecking yes
""")


def serve_once(listener, root, target):
    # sshd -i handles a single accepted socket. We can close just this connection,
    # after actual bytes reach the client, without touching any system daemon.
    channel, _ = listener.accept()
    with (
        channel,
        subprocess.Popen(
            [SSHD, "-i", "-e", "-f", root / "server.conf"], stdin=channel, stdout=channel
        ) as process,
    ):
        try:
            if target:
                deadline = time.monotonic() + 15
                while not target.stat().st_size:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("The test download did not start")
                    time.sleep(0.01)
                assert target.stat().st_size < 1024 * 1024
                channel.shutdown(socket.SHUT_RDWR)
            channel.close()
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()


def exercise(root):
    db = root / "calls.sqlite3"
    initialize(db)
    inbox, remote = root / "inbox", root / "remote files"
    inbox.mkdir()
    remote.mkdir()
    cdr, cmr = remote / SAMPLE.name, remote / SAMPLE_CMR.name
    partial = cdr.with_suffix(".part")
    shutil.copyfile(SAMPLE, partial)
    shutil.copyfile(SAMPLE_CMR, cmr)
    for path in (partial, cmr):
        os.utime(path, (1000, 1000))

    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
        # Reserve a port without listening. Start the server only after the first real refusal.
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(15)
        configure(root, listener.getsockname()[1])
        source = SftpSource("ci-archive", str(remote))
        source.command[1:1] = ["-F", str(root / "client.conf"), "-B", "4096", "-R", "1", "-l", "1024"]
        stop = Event()
        batch = source.batch
        interrupted = []

        def transfer(commands, event):
            if not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
                return batch(commands, event)
            target = None
            if cdr.exists() and not interrupted and commands[0].startswith("-@get"):
                target = Path(shlex.split(commands[0])[-1])
                interrupted.append(target)
            served = pool.submit(serve_once, listener, root, target)
            try:
                return batch(commands, event)
            finally:
                served.result()

        def start_on_retry(timeout):
            assert timeout > 0
            listener.listen(1)
            return False

        source.batch = transfer
        with patch.object(stop, "wait", side_effect=start_on_retry) as retry:
            result = scan(db, inbox, source, stop)
            retry.assert_called_once()
        assert result == Scan(cmr_added=9), result
        with connection(db) as conn:
            assert conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 0
            assert tuple(conn.execute("SELECT count(*), count(call_id) FROM cmrs").fetchone()) == (9, 0)
        print("SFTP: connection refused, reconnected, ignored .part and stored 9 unlinked CMRs")

        # A rate-limited transfer leaves ample time to observe the partial download.
        cdr.write_bytes(SAMPLE.read_bytes() + b"\n" * (1024 * 1024))
        os.utime(cdr, (1000, 1000))

        def finish_upload(timeout):
            assert timeout > 0 and len(interrupted) == 1
            assert not interrupted[0].parent.exists()
            with connection(db) as conn:
                assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1
            partial.replace(cdr)
            return False

        with patch.object(stop, "wait", side_effect=finish_upload) as retry:
            result = scan(db, inbox, source, stop)
            retry.assert_called_once()
        assert result == Scan(added=10), result
        print("SFTP: connection cut during download, no partial import, recovered on retry")
        assert scan(db, inbox, source) == Scan()
        shutil.copy2(cdr, remote / "cdr_duplicate")
        shutil.copy2(cmr, remote / "cmr_duplicate")
        assert scan(db, inbox, source) == Scan()
        with connection(db) as conn:
            assert conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 10
            stats = conn.execute("SELECT count(*), count(call_id), count(DISTINCT call_id) FROM cmrs")
            assert tuple(stats.fetchone()) == (9, 9, 7)
            assert conn.execute("SELECT count(*) FROM imports").fetchone()[0] == 2
            assert conn.execute("SELECT count(*) FROM sources").fetchone()[0] == 4
        assert cdr.read_bytes() == SAMPLE.read_bytes() and cmr.read_bytes() == SAMPLE_CMR.read_bytes()
        print("SFTP: 10 calls, 9 CMRs linked to 7 calls, replay and renamed duplicates verified")


def main():
    if (
        not __debug__
        or sys.platform != "linux"
        or os.geteuid() == 0
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        raise RuntimeError("Expected an unprivileged GitHub-hosted Linux runner")
    if not os.access(SSHD, os.X_OK) or not shutil.which("sftp") or not shutil.which("ssh-keygen"):
        raise RuntimeError("This test requires the OpenSSH server and client")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=Path.home()) as folder:
        exercise(Path(folder))


if __name__ == "__main__":
    main()
