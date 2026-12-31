import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import call, patch

from calllog.__main__ import SAMPLE, SAMPLE_CMR
from calllog.collector import Scan, SftpSource, cucm_name, scan, sftp_error
from calllog.store import connection, initialize


def listing(files):
    return "\n".join(f"-rw------- 1 1 1 {len(data)} Nov 24 10:00 {name}" for name, data in files.items())


def destinations(commands):
    for command in commands:
        if command.startswith("-@get "):
            _, _, name, target = shlex.split(command)
            yield name, Path(target)


def write(path, data):
    path.write_bytes(data)
    os.utime(path, (1000, 1000))


class SftpRecoveryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "journal.db"
        initialize(self.db)
        self.inbox = root / "inbox"
        self.inbox.mkdir()
        self.remote = SftpSource("test", ".")
        self.stop = Event()
        self.files = {"cdr_sample": SAMPLE.read_bytes(), "cmr_sample": SAMPLE_CMR.read_bytes()}

    def counts(self):
        with connection(self.db) as conn:
            return tuple(
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("calls", "cmrs", "imports", "sources")
            )

    def collect(self):
        return scan(self.db, self.inbox, self.remote, self.stop)

    def test_disconnect_discards_whole_batch_then_relists_and_downloads_from_scratch(self):
        # A complete CMR and a syntactically valid CDR prefix are both unverified at disconnect.
        partial = b"".join(SAMPLE.read_bytes().splitlines(keepends=True)[:4])
        discarded = []
        lists = []

        def batch(commands, stop):
            if commands == ["@ls -ln"]:
                lists.append(1)
                return listing(self.files)
            paths = dict(destinations(commands))
            if not discarded:
                write(paths["cmr_sample"], self.files["cmr_sample"])
                write(paths["cdr_sample"], partial)
                discarded.extend(paths.values())
                raise ConnectionResetError("connection reset")
            self.assertEqual(set(paths), {"cdr_replaced", "cmr_sample"})
            for name, path in paths.items():
                self.assertNotIn(path, discarded)
                self.assertEqual(path.stat().st_size, 0)
                write(path, self.files[name])
            return listing(self.files)

        def reconnect(delay):
            self.assertEqual(self.counts(), (0, 0, 0, 0))
            self.assertFalse(any(path.parent.exists() for path in discarded))
            self.files["cdr_replaced"] = self.files.pop("cdr_sample")
            return False

        with (
            patch.object(self.remote, "batch", side_effect=batch),
            patch.object(self.stop, "wait", side_effect=reconnect) as wait,
            self.assertLogs("calllog.collector", "WARNING"),
        ):
            self.assertEqual(self.collect(), Scan(added=10, cmr_added=9))
            wait.assert_called_once_with(1)
            self.assertEqual(len(lists), 2)
            self.assertEqual(self.collect(), Scan())
        self.assertEqual(self.counts(), (10, 9, 2, 2))
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(call_id) FROM cmrs").fetchone()[0], 9)

    def test_retry_budget_and_next_poll(self):
        script = "import sys; sys.stderr.write('Connection closed'); sys.exit(255)"
        self.remote = SftpSource("test", ".", [sys.executable, "-c", script])
        with (
            patch.object(self.stop, "wait", return_value=False) as wait,
            patch.object(self.remote, "batch", wraps=self.remote.batch) as batch,
            self.assertLogs("calllog.collector", "ERROR"),
        ):
            self.assertEqual(self.collect(), Scan(errors=1))
            self.assertEqual(batch.call_count, 3)
            self.assertEqual(wait.call_args_list, [call(1), call(2)])
        self.assertEqual(self.counts(), (0, 0, 0, 0))
        with patch.object(self.remote, "batch", return_value=""):
            self.assertEqual(self.collect(), Scan())

    def test_disconnect_in_second_group_keeps_first_group_and_does_not_repeat_it(self):
        files = {f"cdr_{i}": SAMPLE.read_bytes() for i in range(64)}
        files["cmr_last"] = SAMPLE_CMR.read_bytes()
        groups = []

        def batch(commands, stop):
            if commands == ["@ls -ln"]:
                return listing(files)
            targets = dict(destinations(commands))
            groups.append(len(targets))
            if len(groups) == 2:
                self.assertEqual(self.counts(), (10, 0, 1, 64))
                raise BrokenPipeError()
            for name, path in targets.items():
                write(path, files[name])
            return listing({k: files[k] for k in targets})

        with (
            patch.object(self.remote, "batch", side_effect=batch),
            patch.object(self.stop, "wait", return_value=False),
            self.assertLogs("calllog.collector", "WARNING"),
        ):
            self.assertEqual(self.collect(), Scan(added=10, cmr_added=9))
        self.assertEqual(groups, [64, 1, 1])
        self.assertEqual(self.counts(), (10, 9, 2, 65))

    def test_new_file_waits_until_its_timestamp_settles(self):
        files = {"cdr_sample": self.files["cdr_sample"]}

        def batch(commands, stop):
            for name, path in destinations(commands):
                write(path, files[name])
            return listing(files)

        with patch.object(self.remote, "batch", side_effect=batch):
            with patch("calllog.collector.time.time", return_value=1029):
                self.assertEqual(self.collect(), Scan(pending=1))
            self.assertEqual(self.counts(), (0, 0, 0, 0))
            with patch("calllog.collector.time.time", return_value=1030):
                self.assertEqual(self.collect(), Scan(added=10))

    def test_stop_during_backoff_does_not_attempt_another_connection(self):
        def cancel(delay):
            self.stop.set()
            return True

        with (
            patch.object(self.remote, "batch", side_effect=subprocess.TimeoutExpired("sftp", 1)) as batch,
            patch.object(self.stop, "wait", side_effect=cancel),
            self.assertLogs("calllog.collector", "WARNING"),
        ):
            self.assertEqual(self.collect(), Scan())
            batch.assert_called_once()

    def test_no_retry_for_access_or_configuration_errors(self):
        for reason in (
            "Permission denied (publickey).\nConnection closed",
            "Host key verification failed.\nConnection closed",
            "Bad configuration option\nConnection closed",
            "Couldn't canonicalize: No such file or directory",
        ):
            with (
                self.subTest(reason=reason),
                patch.object(self.remote, "batch", side_effect=sftp_error(reason)) as batch,
                patch.object(self.stop, "wait") as wait,
                self.assertLogs("calllog.collector", "ERROR"),
            ):
                self.assertEqual(self.collect(), Scan(errors=1))
                batch.assert_called_once()
                wait.assert_not_called()

    def test_valid_prefix_and_empty_file_are_not_marked_as_imported(self):
        files = {"cdr_sample": self.files["cdr_sample"], "cmr_empty": b""}
        complete = False

        def batch(commands, stop):
            if commands != ["@ls -ln"]:
                ((name, path),) = destinations(commands)
                self.assertEqual(name, "cdr_sample")
                data = files[name]
                write(path, data if complete else b"".join(data.splitlines(keepends=True)[:5]))
            return listing(files)

        with patch.object(self.remote, "batch", side_effect=batch):
            with self.assertLogs("calllog.collector", "ERROR"):
                self.assertEqual(self.collect(), Scan(errors=1, pending=1))
            self.assertEqual(self.counts(), (0, 0, 0, 0))
            complete = True
            self.assertEqual(self.collect(), Scan(added=10, pending=1))
        self.assertEqual(self.counts(), (10, 0, 1, 1))

    def test_temporary_names_for_both_record_types(self):
        for prefix in ("cdr_", "CMR_"):
            for suffix in (
                "part",
                "partial",
                "tmp",
                "FILEPART",
                "download",
                "crdownload",
                "incomplete",
                "upload",
            ):
                self.assertFalse(cucm_name(prefix + "example." + suffix))
            self.assertTrue(cucm_name(prefix + "example"))
