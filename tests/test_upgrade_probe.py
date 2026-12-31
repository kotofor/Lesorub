import json
import secrets
import tempfile
import unittest
from pathlib import Path

from calllog.auth import change_password
from calllog.store import connection, initialize
from tools.upgrade_probe import USERS, compare, seed, snapshot


class UpgradeProbeTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "calls.sqlite3"
        self.marker = root / "ci-marker.part"
        initialize(self.db)
        self.accounts = {name: secrets.token_urlsafe(32) for name in USERS}
        seed(self.db, self.marker, self.accounts)
        self.original = snapshot(self.db, self.marker)

    def test_seed_only_once_and_snapshot_excludes_secrets(self):
        with self.assertRaisesRegex(RuntimeError, "fresh volume"):
            seed(self.db, self.marker, self.accounts)
        compare(self.original, snapshot(self.db, self.marker))
        data = json.dumps(self.original)
        for name, password in self.accounts.items():
            self.assertNotIn(name, data)
            self.assertNotIn(password, data)
        self.assertNotIn("argon2", data)

    def test_changed_credentials_fail_even_if_both_accounts_exist(self):
        change_password(self.db, USERS[1], secrets.token_urlsafe(32))
        with self.assertRaisesRegex(AssertionError, "accounts"):
            compare(self.original, snapshot(self.db, self.marker))

    def test_detects_changes_even_when_all_counts_match(self):
        with connection(self.db) as conn, conn:
            conn.execute("UPDATE calls SET duration=duration+1 WHERE id=1")
            conn.execute("UPDATE cmrs SET lost=lost+1 WHERE id=1")
        self.marker.write_bytes(b"changed")
        with self.assertRaisesRegex(AssertionError, "calls, cmrs, inbox"):
            compare(self.original, snapshot(self.db, self.marker))

    def test_missing_measurement_fails_before_comparison(self):
        with connection(self.db) as conn, conn:
            conn.execute("DELETE FROM cmrs WHERE id=1")
        with self.assertRaisesRegex(AssertionError, "CMR associations"):
            snapshot(self.db, self.marker)
