import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from calllog.__main__ import SAMPLE, SAMPLE_CMR, build_app, data_path
from calllog.store import connection, import_file, initialize


class PrivacyTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.home / "db"

    def test_journal_connections_use_restricted_sqlite_settings(self):
        initialize(self.db)
        with connection(self.db) as conn:
            self.assertEqual(conn.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED), 0)
            if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
                self.assertTrue(conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE))
            if hasattr(sqlite3, "SQLITE_DBCONFIG_TRUSTED_SCHEMA"):
                self.assertFalse(conn.getconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA))
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_external_private_directory_and_explicit_settings(self):
        with patch.object(Path, "home", return_value=self.home), patch.dict(os.environ, {}, clear=True):
            path = data_path("CDR_DB", "calls.sqlite3")
            self.assertEqual(path, self.home / ".local/share/lesorub/calls.sqlite3")
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(data_path("CDR_INBOX", "inbox").parent, path.parent)
            path.parent.chmod(0o755)
            with self.assertRaises(ValueError):
                data_path("CDR_DB", "calls.sqlite3")
            os.environ["CDR_DB"] = str(self.db)
            self.assertEqual(data_path("CDR_DB", "calls.sqlite3"), self.db)

    def test_existing_standalone_installation_keeps_database_and_inbox(self):
        legacy = self.home / ".local/share/cucm-calllog"
        legacy.mkdir(parents=True, mode=0o700)
        db = legacy / "calls.sqlite3"
        initialize(db)
        import_file(db, SAMPLE)
        with patch.object(Path, "home", return_value=self.home), patch.dict(os.environ, {}, clear=True):
            with connection(data_path("CDR_DB", "calls.sqlite3")) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 10)
            self.assertEqual(data_path("CDR_INBOX", "inbox"), legacy / "inbox")
            self.assertFalse((legacy.parent / "lesorub").exists())
            legacy.chmod(0o755)
            with self.assertRaises(ValueError):
                data_path("CDR_DB", "calls.sqlite3")

    def test_known_billing_secrets_are_redacted_before_storage(self):
        initialize(self.db)
        for sample, table in ((SAMPLE, "calls"), (SAMPLE_CMR, "cmrs")):
            lines = sample.read_text().splitlines()
            path = self.home / sample.name
            fields = ",authorizationCodeValue,clientMatterCode,Password,P_IN"
            path.write_text(lines[0] + fields + "\n" + lines[-1] + ",sensitive" * 4 + "\n")
            self.assertEqual(import_file(self.db, path), 1)
            with connection(self.db) as conn:
                raw = conn.execute(f"SELECT source_fields FROM {table}").fetchone()[0]
            self.assertNotIn("sensitive", raw)
            self.assertEqual(raw.count("Скрыто"), 4)

    def test_all_routes_check_host(self):
        initialize(self.db)
        app = build_app(self.db, ZoneInfo("UTC"), re.compile("[0-9]{4}"))
        with TestClient(app, base_url="http://localhost") as client:
            for path in ("/", "/import", "/export.xlsx", "/calls/1"):
                response = client.get(path, headers={"Host": "unexpected.example"})
                self.assertEqual(response.status_code, 400)
                self.assertNotIn("content-disposition", response.headers)
