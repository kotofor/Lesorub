import logging
import os
import re
import signal
import stat
import subprocess
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from .store import FileChanged, InvalidCDR, already_seen, connection, file_stamp, import_batch

LOG = logging.getLogger(__name__)
SETTLE_SECONDS = 30
SFTP_TIMEOUT = 300
SFTP_RETRY_DELAYS = (1, 2)
IGNORED_SUFFIXES = (
    ".part",
    ".partial",
    ".tmp",
    ".filepart",
    ".download",
    ".crdownload",
    ".incomplete",
    ".upload",
    ".gz",
    ".zip",
)


def cucm_name(name):
    return bool(re.fullmatch(r"c[dm]r_[\w.-]+", name, re.IGNORECASE)) and not name.lower().endswith(
        IGNORED_SUFFIXES
    )


@dataclass
class Scan:
    added: int = 0
    cmr_added: int = 0
    errors: int = 0
    pending: int = 0

    def load(self, db, path, **kwargs):
        try:
            counts = import_batch(db, path, **kwargs)
            self.added += counts.calls
            self.cmr_added += counts.cmrs
        except FileChanged, FileNotFoundError:
            self.pending += 1
        except (InvalidCDR, OSError) as exc:
            LOG.error("%s: %s", Path(kwargs.get("source") or path).name, exc)
            self.errors += 1


def sftp_quote(value):
    if any(c in value for c in "\r\n\0"):
        raise ValueError("путь SFTP содержит недопустимый символ")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def listed_files(listing):
    # OpenSSH's numeric long listing has eight metadata columns, then the basename.
    for line in listing.splitlines():
        if not line.startswith("-"):
            continue
        parts = line.split(None, 8)
        if len(parts) != 9 or not parts[4].isdecimal():
            raise ValueError("не удалось разобрать список файлов SFTP")
        name = parts[8]
        if cucm_name(name):
            yield name, (int(parts[4]), " ".join(parts[4:8]))


def sftp_error(stderr):
    # OpenSSH can append "Connection closed" even after refusing a host key or login.
    # LC_ALL=C in batch() keeps its diagnostics independent of the host locale.
    text = stderr.casefold()
    permanent = (
        "permission denied",
        "authentication failed",
        "authentication failures",
        "host key",
        "identification has changed",
        "bad configuration",
        "bad owner or permissions",
        "no matching",
    )
    temporary = (
        "connection closed",
        "closed by remote host",
        "connection reset",
        "connection refused",
        "connection timed out",
        "operation timed out",
        "broken pipe",
        "lost connection",
        "no route to host",
        "network is unreachable",
        "temporary failure in name resolution",
        "timeout, server",
    )
    # Keep terminal control sequences and multi-line diagnostics out of the log.
    message = "".join(c if c.isprintable() else " " for c in stderr[:512]).strip()
    if not any(s in text for s in permanent) and any(s in text for s in temporary):
        return ConnectionError(message)
    return OSError(message or "ошибка сеанса SFTP")


class SftpSource:
    def __init__(self, host, directory, command=None):
        if not re.fullmatch(r"(?:\w[\w.-]*@)?\w[\w.-]*", host):
            raise ValueError("CDR_SFTP_HOST должен содержать имя узла или псевдоним из SSH config")
        # A relative directory is resolved against the remote account's home.
        location = directory.rstrip("/") or "/"
        if not location.startswith("/") and location != ".":
            location = "./" + location
        self.source = f"sftp://{host}/{location.lstrip('/')}/"
        self.cd = "@cd " + sftp_quote(directory)
        self.command = command or [
            "sftp",
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            "-oUpdateHostKeys=no",
            "-oVerifyHostKeyDNS=no",
            "-oForwardAgent=no",
            "-oClearAllForwardings=yes",
            "-oControlPath=none",
            "-oConnectTimeout=10",
            "-oConnectionAttempts=1",
            "-oServerAliveInterval=15",
            "-oServerAliveCountMax=3",
            "-b",
            "-",
            host,
        ]

    def batch(self, commands, stop=None):
        payload = "\n".join([self.cd, *commands]) + "\n"
        deadline = time.monotonic() + SFTP_TIMEOUT
        with subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            umask=0o077,
            env={**os.environ, "LC_ALL": "C"},
        ) as client:
            try:
                while stop is None or not stop.is_set():
                    try:
                        remaining = deadline - time.monotonic()
                        interval = min(remaining, 0.25) if stop is not None else remaining
                        stdout, stderr = client.communicate(payload, timeout=interval)
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise subprocess.TimeoutExpired(self.command, SFTP_TIMEOUT) from None
                        # communicate retains the unwritten input when resumed after a timeout.
                        payload = None
                        continue
                    if client.returncode:
                        raise sftp_error(stderr)
                    return stdout
                return ""
            finally:
                if client.returncode is None:
                    # The SSH transport inherits the SFTP client's private process group.
                    with suppress(ProcessLookupError):
                        os.killpg(client.pid, signal.SIGKILL)
                    client.communicate()

    def collect(self, db, report, stop=None):
        stop = stop or Event()
        handled = set()
        for attempt in range(len(SFTP_RETRY_DELAYS) + 1):
            if stop.is_set():
                return
            try:
                self._collect_once(db, report, stop, handled)
                return
            except ConnectionError, TimeoutError, subprocess.TimeoutExpired:
                if stop.is_set():
                    return
                if attempt == len(SFTP_RETRY_DELAYS):
                    raise
                delay = SFTP_RETRY_DELAYS[attempt]
                LOG.warning("SFTP: связь прервана, повторное подключение через %d с", delay)
                if stop.wait(delay):
                    return

    def _collect_once(self, db, report, stop, handled):
        # A broken transfer invalidates the batch. Relist and start with fresh local files.
        listing = self.batch(["@ls -ln"], stop)
        pending = []
        with connection(db) as conn:
            for name, (size, stamp) in listed_files(listing):
                if stop.is_set():
                    return
                if name in handled:
                    continue
                if size == 0:
                    report.pending += 1
                    handled.add(name)
                elif not already_seen(conn, self.source + name, stamp):
                    pending.append((name, size, stamp))
        for offset in range(0, len(pending), 64):
            if stop.is_set():
                return
            group = pending[offset : offset + 64]
            with tempfile.TemporaryDirectory(prefix="cucm-cdr-") as tmp:
                commands = []
                for index, (name, _, _) in enumerate(group):
                    # Numeric local names avoid case collisions on macOS filesystems.
                    path = Path(tmp) / str(index)
                    path.touch(mode=0o600, exist_ok=False)
                    target = sftp_quote(str(path))
                    commands.append(f"-@get -p {sftp_quote(name)} {target}")
                    commands.append(f"-@ls -ln {sftp_quote(name)}")
                after = dict(listed_files(self.batch(commands, stop)))
                for index, (name, size, stamp) in enumerate(group):
                    if stop.is_set():
                        return
                    path = Path(tmp) / str(index)
                    self._load_download(db, report, path, name, (size, stamp), after.get(name))
                    handled.add(name)

    def _load_download(self, db, report, path, name, before, after):
        size, stamp = before
        try:
            if after is None or not stat.S_ISREG(path.lstat().st_mode):
                raise OSError("не удалось получить и проверить файл")
            # get -p preserves mtime for settlement checks, but also copies remote permissions.
            path.chmod(0o600)
            if after != before:
                report.pending += 1
                return
            info = path.stat()
            if info.st_size != size:
                raise OSError("неполная загрузка")
        except OSError as exc:
            LOG.error("SFTP: %s: %s", name, exc)
            report.errors += 1
            return
        now = time.time()
        if now - info.st_mtime < SETTLE_SECONDS:
            report.pending += 1
            return
        # ls only shows minutes. Recheck a file written in this minute on the next scan.
        if info.st_mtime // 60 == now // 60:
            stamp += f":{int(info.st_mtime)}"
        report.load(db, path, source=self.source + name, stamp=stamp)


def scan(db, inbox, remote=None, stop=None):
    stop = stop or Event()
    report = Scan()
    if stop.is_set():
        return report
    try:
        with connection(db) as conn:
            for path in sorted(inbox.resolve().iterdir()):
                if stop.is_set():
                    return report
                if not cucm_name(path.name):
                    continue
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    report.pending += 1
                    continue
                except OSError as exc:
                    LOG.error("%s: %s", path.name, exc)
                    report.errors += 1
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if time.time() - info.st_mtime < SETTLE_SECONDS:
                    report.pending += 1
                    continue
                stamp = file_stamp(info)
                if not already_seen(conn, str(path), stamp):
                    report.load(db, path, stamp=stamp)
    except OSError as exc:
        LOG.error("Каталог приёма: %s", exc)
        report.errors += 1
    if remote and not stop.is_set():
        try:
            remote.collect(db, report, stop=stop)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            LOG.error("SFTP: %s", exc)
            report.errors += 1
    return report
