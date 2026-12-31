import os
import shlex
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from calllog.__main__ import main
from calllog.collector import Scan, SftpSource, scan
from calllog.store import ImportCounts, connection, initialize

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "cdr_Demo_01_202611240900_1"


class CollectorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inbox = self.root / "incoming"
        self.inbox.mkdir()
        self.db = self.root / "journal.db"
        initialize(self.db)

    def test_sftp_configuration_requires_a_client_before_opening_database(self):
        db = self.root / "unused.db"
        for action in ("scan", "serve"):
            with (
                self.subTest(action=action),
                patch.dict(os.environ, CDR_DB=str(db), CDR_SFTP_HOST="archive", clear=True),
                patch.object(sys, "argv", ["calllog", action]),
                patch("logging.basicConfig"),
                patch("os.umask"),
                patch("shutil.which", return_value=None),
                patch("calllog.__main__.serve") as serve,
                patch("calllog.__main__.scan") as collect,
                redirect_stderr(StringIO()) as error,
            ):
                with self.assertRaises(SystemExit) as raised:
                    main()
                self.assertEqual(raised.exception.code, 1)
                self.assertIn("CDR_SFTP_HOST", error.getvalue())
                self.assertIn("LESORUB_VARIANT=full", error.getvalue())
                self.assertFalse(db.exists())
                serve.assert_not_called()
                collect.assert_not_called()

    def test_local_scan_without_sftp_client(self):
        cdr = self.inbox / SAMPLE.name
        cdr.write_bytes(SAMPLE.read_bytes())
        os.utime(cdr, (1000, 1000))
        with (
            patch.dict(os.environ, CDR_DB=str(self.db), CDR_INBOX=str(self.inbox), clear=True),
            patch.object(sys, "argv", ["calllog", "scan"]),
            patch("logging.basicConfig"),
            patch("os.umask"),
            patch("shutil.which", return_value=None),
        ):
            self.assertEqual(main(), 0)
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 10)

    def test_stop_between_files_skips_remaining_sources(self):
        stop = Event()
        remote = Mock()
        for name in ("cdr_1", "cdr_2"):
            path = self.inbox / name
            path.touch()
            os.utime(path, (1000, 1000))

        def finish_first(*args, **kwargs):
            stop.set()
            return ImportCounts(1)

        with patch("calllog.collector.import_batch", side_effect=finish_first) as load:
            self.assertEqual(scan(self.db, self.inbox, remote, stop=stop), Scan(added=1))
            load.assert_called_once()
            remote.collect.assert_not_called()

    def test_stop_interrupts_client_and_its_transport(self):
        ready = self.root / "ready"
        # A child inherits the client's pipes. Stopping only the parent would leave them open.
        script = """
import subprocess, sys, time
from pathlib import Path
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
Path(sys.argv[1]).touch()
time.sleep(5)
"""
        remote = SftpSource("test", ".", [sys.executable, "-c", script, str(ready)])
        stop = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(scan, self.db, self.inbox, remote, stop)
            deadline = time.monotonic() + 3
            while not ready.exists() and not task.done() and time.monotonic() < deadline:
                time.sleep(0.01)
            stop.set()
            self.assertTrue(ready.exists())
            self.assertEqual(task.result(timeout=2), Scan())

    def test_changed_and_short_downloads_do_not_hide_valid_file(self):
        remote = SftpSource("test", ".")
        payload = SAMPLE.read_bytes()

        def listing(changed):
            return "\n".join(
                f"-rw------- 1 1 1 {len(payload)} Nov 24 {stamp} cdr_{name}"
                for name, stamp in (
                    ("changing", changed),
                    ("short", "10:00"),
                    ("absent", "10:00"),
                    ("ok", "10:00"),
                )
            )

        def download(commands, stop):
            if commands == ["@ls -ln"]:
                return listing("10:00")
            for command in commands:
                if command.startswith("-@get"):
                    _, _, name, target = shlex.split(command)
                    if name != "cdr_absent":
                        Path(target).write_bytes(payload[:64] if name == "cdr_short" else payload)
                        os.utime(target, (1000, 1000))
            return listing("10:01")

        with (
            patch.object(remote, "batch", side_effect=download),
            self.assertLogs("calllog.collector", "ERROR"),
        ):
            result = scan(self.db, self.inbox, remote)
        self.assertEqual(result, Scan(added=10, errors=2, pending=1))
        with connection(self.db) as conn:
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT source FROM sources")], [remote.source + "cdr_ok"]
            )

    def test_stalled_session_is_reported_as_error(self):
        remote = SftpSource("test", ".", [sys.executable, "-c", "import time; time.sleep(5)"])
        with (
            patch("calllog.collector.SFTP_TIMEOUT", 0.1),
            patch("calllog.collector.SFTP_RETRY_DELAYS", (0, 0)),
            self.assertLogs("calllog.collector", "ERROR"),
        ):
            self.assertEqual(scan(self.db, self.inbox, remote), Scan(errors=1))

    def test_sftp_batch_is_private_and_diagnostics_are_one_line(self):
        remote = SftpSource("test", ".")
        for option in (
            "StrictHostKeyChecking=yes",
            "UpdateHostKeys=no",
            "VerifyHostKeyDNS=no",
            "ForwardAgent=no",
            "ClearAllForwardings=yes",
            "ControlPath=none",
        ):
            self.assertIn("-o" + option, remote.command)
        script = "import sys; sys.stderr.write('first\\nsecond\\x1b' + 'x'*600); sys.exit(1)"
        remote = SftpSource("test", ".", [sys.executable, "-c", script])
        with self.assertRaises(OSError) as exc:
            remote.batch([])
        message = str(exc.exception)
        self.assertTrue(message.startswith("first second"))
        self.assertTrue(message.isprintable())
        self.assertLessEqual(len(message), 512)

    def test_sftp_download_keeps_mtime_but_drops_remote_permissions(self):
        remote = SftpSource("test", ".")
        listing = "-rw-rw-rw- 1 1 1 4 Nov 24 10:00 cdr_1"

        def download(commands, stop):
            if commands != ["@ls -ln"]:
                path = Path(shlex.split(commands[0])[-1])
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.write_bytes(b"demo")
                path.chmod(0o666)
                os.utime(path, (1000, 1000))
            return listing

        def verify(db, path, **kwargs):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_mtime, 1000)
            return ImportCounts(1)

        with (
            patch.object(remote, "batch", side_effect=download),
            patch("calllog.collector.import_batch", side_effect=verify),
        ):
            self.assertEqual(scan(self.db, self.inbox, remote), Scan(added=1))

    def test_sftp_rechecks_the_current_minute_then_skips_old_files(self):
        remote = SftpSource("test", ".")
        payload = SAMPLE.read_bytes()
        listing = f"-rw------- 1 1 1 {len(payload)} Nov 24 10:00 cdr_1"
        transfers = []

        def download(commands, stop):
            if commands != ["@ls -ln"]:
                target = Path(shlex.split(commands[0])[-1])
                target.write_bytes(payload)
                os.utime(target, (1200, 1200))
                transfers.append(target)
            return listing

        with patch.object(remote, "batch", side_effect=download):
            with patch("calllog.collector.time.time", return_value=1235):
                self.assertEqual(scan(self.db, self.inbox, remote), Scan(added=10))
            with patch("calllog.collector.time.time", return_value=1265):
                self.assertEqual(scan(self.db, self.inbox, remote), Scan())
                self.assertEqual(scan(self.db, self.inbox, remote), Scan())
        self.assertEqual(len(transfers), 2)
