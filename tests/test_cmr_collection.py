import os
import shutil
import tempfile
import unittest
from pathlib import Path

from calllog.collector import Scan, SftpSource, scan
from calllog.store import connection, initialize

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CDR = EXAMPLES / "cdr_Demo_01_202611240900_1"
CMR = EXAMPLES / "cmr_Demo_01_202611240900_1"


class CMRCollectionTest(unittest.TestCase):
    def check_delivery(self, *, sftp_server=None, uppercase=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = root / "calls.db"
        initialize(db)
        inbox = root / "incoming"
        inbox.mkdir()
        source = inbox
        remote = None
        if sftp_server:
            source = root / "remote files"
            source.mkdir()
            remote = SftpSource("test", str(source), ["sftp", "-D", sftp_server, "-b", "-", "local"])

        def target(sample):
            name = sample.name
            return source / (name[:3].upper() + name[3:] if uppercase else name)

        cmr = target(CMR)
        cdr = target(CDR)
        shutil.copyfile(CMR, cmr)
        partial = cdr.with_suffix(".part")
        shutil.copyfile(CDR, partial)
        # If either unfinished diagnostics file is processed the scan must fail.
        cmr.with_suffix(".part").write_bytes(b"incomplete")
        cmr.with_suffix(".tmp").write_bytes(b"incomplete")
        cdr.with_suffix(".tmp").write_bytes(b"incomplete")
        for path in source.iterdir():
            os.utime(path, (1000, 1000))

        self.assertEqual(scan(db, inbox, remote), Scan(cmr_added=9))
        with connection(db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)
            self.assertEqual(
                tuple(conn.execute("SELECT COUNT(*), COUNT(call_id) FROM cmrs").fetchone()), (9, 0)
            )

        partial.rename(cdr)
        self.assertEqual(scan(db, inbox, remote), Scan(added=10))
        self.assertEqual(scan(db, inbox, remote), Scan())
        with connection(db) as conn:
            self.assertEqual(
                tuple(conn.execute("SELECT COUNT(*), COUNT(call_id) FROM cmrs").fetchone()), (9, 9)
            )
            counts = conn.execute("""
                SELECT COUNT(cmrs.call_id) FROM calls LEFT JOIN cmrs ON cmrs.call_id = calls.id
                GROUP BY calls.id ORDER BY calls.started
            """)
            self.assertEqual([row[0] for row in counts], [1, 2, 0, 0, 0, 1, 1, 1, 1, 2])
        self.assertEqual(cmr.read_bytes(), CMR.read_bytes())
        self.assertEqual(cdr.read_bytes(), CDR.read_bytes())

    def test_local_diagnostics_arrive_before_calls(self):
        for uppercase in (False, True):
            with self.subTest(uppercase=uppercase):
                self.check_delivery(uppercase=uppercase)

    def test_sftp_diagnostics_arrive_before_calls(self):
        paths = (
            "/usr/libexec/sftp-server",
            "/usr/lib/ssh/sftp-server",
            "/usr/lib/openssh/sftp-server",
            "/usr/libexec/openssh/sftp-server",
        )
        server = next((path for path in paths if os.access(path, os.X_OK)), None)
        if not server or not shutil.which("sftp"):
            self.skipTest("требуется подсистема OpenSSH SFTP")
        for uppercase in (False, True):
            with self.subTest(uppercase=uppercase):
                self.check_delivery(sftp_server=server, uppercase=uppercase)
