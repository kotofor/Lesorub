import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from calllog import auth
from calllog.store import connection, initialize


class AccountTest(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "accounts.sqlite3"
        initialize(self.db)
        self.password = secrets.token_urlsafe(24)

    def test_empty_database_and_case_insensitive_accounts(self):
        self.assertEqual(auth.list_users(self.db), [])
        auth.add_user(self.db, "Office-1", self.password)
        auth.add_user(self.db, "a.test_2", self.password)
        initialize(self.db)
        self.assertEqual(auth.list_users(self.db), ["a.test_2", "Office-1"])
        with self.assertRaises(ValueError):
            auth.add_user(self.db, "office-1", secrets.token_urlsafe(18))
        token = auth.login(self.db, "office-1", self.password)
        self.assertEqual(auth.current_user(self.db, token), "Office-1")
        with connection(self.db) as conn:
            passwords = [r[0] for r in conn.execute("SELECT password_hash FROM auth_users")]
            self.assertTrue(all(h.startswith("$argon2id$") for h in passwords))
            self.assertNotEqual(passwords[0], passwords[1])
            dump = "\n".join(conn.iterdump())
            self.assertNotIn(self.password, dump)
            self.assertNotIn(token, dump)

    def test_boundaries_and_errors_do_not_echo_passwords(self):
        for username in ("", "user name", "юзер", "test\n", "a" * 65, "a@b", None):
            with self.subTest(username=username), self.assertRaises(ValueError):
                auth.add_user(self.db, username, self.password)
        for size in (14, 257):
            password = "ё" * size
            with self.subTest(size=size), self.assertRaises(ValueError) as error:
                auth.add_user(self.db, "u", password)
            self.assertNotIn(password, str(error.exception))
        for size in (15, 256):
            password = "ё" * size
            username = str(size).ljust(64, "x")
            auth.add_user(self.db, username, password)
            self.assertIsNotNone(auth.login(self.db, username, password))
        with self.assertRaises(ValueError):
            auth.delete_user(self.db, "missing")
        with self.assertRaises(ValueError):
            auth.change_password(self.db, "missing", self.password)

    def test_unknown_user_and_wrong_password_both_run_verification(self):
        auth.add_user(self.db, "office", self.password)
        with patch.object(auth, "_HASHER", wraps=auth._HASHER) as hasher:
            self.assertIsNone(auth.login(self.db, "missing", self.password))
            self.assertIsNone(auth.login(self.db, "office", secrets.token_urlsafe(18)))
            self.assertEqual(hasher.verify.call_count, 2)
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM auth_sessions").fetchone()[0], 0)
        for token in (None, "", "a" * 43, "я" * 43, "a" * 5000):
            self.assertIsNone(auth.current_user(self.db, token))
            auth.logout(self.db, token)

    def test_password_change_logout_and_account_deletion_revoke_sessions(self):
        auth.add_user(self.db, "user", self.password)
        first = auth.login(self.db, "user", self.password)
        second = auth.login(self.db, "user", self.password)
        self.assertNotEqual(first, second)
        auth.logout(self.db, first)
        self.assertIsNone(auth.current_user(self.db, first))
        self.assertEqual(auth.current_user(self.db, second), "user")
        third = auth.login(self.db, "user", self.password)
        new_password = secrets.token_urlsafe(20)
        auth.change_password(self.db, "User", new_password)
        self.assertIsNone(auth.current_user(self.db, second))
        self.assertIsNone(auth.current_user(self.db, third))
        self.assertIsNone(auth.login(self.db, "user", self.password))
        last = auth.login(self.db, "USER", new_password)
        self.assertEqual(auth.current_user(self.db, last), "user")
        auth.delete_user(self.db, "USER")
        self.assertIsNone(auth.current_user(self.db, last))
        self.assertEqual(auth.list_users(self.db), [])

    def test_absolute_expiry_and_per_account_limit(self):
        auth.add_user(self.db, "a", self.password)
        auth.add_user(self.db, "b", self.password)
        with patch("calllog.auth.time.time", return_value=1000) as clock:
            other = auth.login(self.db, "b", self.password)
            tokens = [auth.login(self.db, "a", self.password) for _ in range(auth.MAX_SESSIONS + 1)]
            self.assertIsNone(auth.current_user(self.db, tokens[0]))
            self.assertEqual(auth.current_user(self.db, other), "b")
            clock.return_value += auth.SESSION_SECONDS - 1
            self.assertTrue(all(auth.current_user(self.db, token) == "a" for token in tokens[1:]))
            clock.return_value += 1
            self.assertIsNone(auth.current_user(self.db, tokens[-1]))
            self.assertIsNotNone(auth.login(self.db, "a", self.password))
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM auth_sessions").fetchone()[0], 1)

    def test_password_reset_during_login_cannot_create_stale_session(self):
        auth.add_user(self.db, "a", self.password)
        verify = auth._HASHER.verify

        def verify_then_reset(*args):
            result = verify(*args)
            auth.change_password(self.db, "a", secrets.token_urlsafe(20))
            return result

        with patch.object(auth, "_HASHER", wraps=auth._HASHER) as hasher:
            hasher.verify.side_effect = verify_then_reset
            self.assertIsNone(auth.login(self.db, "a", self.password))
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM auth_sessions").fetchone()[0], 0)
