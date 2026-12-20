import os
import re
import secrets
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from calllog.__main__ import SAMPLE, build_app, main
from calllog.auth import add_user, change_password, list_users
from calllog.store import import_file, initialize
from tests.session import csrf


class AccessTest(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "calls.db"
        initialize(self.db)
        import_file(self.db, SAMPLE)
        self.password = secrets.token_urlsafe(24)
        self.client = self.make_client()

    def make_client(self, *, demo=False, secure=False):
        with patch.dict(os.environ, CDR_SECURE_COOKIE=str(int(secure))):
            app = build_app(self.db, ZoneInfo("UTC"), re.compile("[0-9]{4}"), demo=demo)
        base = "https://localhost" if secure else "http://localhost"
        return self.enterContext(TestClient(app, base_url=base, follow_redirects=False))

    def submit(self, *, password=None, client=None, **extra):
        client = client or self.client
        form = {
            "csrf": csrf(client.get("/login").text),
            "username": "alice",
            "password": password or self.password,
        }
        return client.post("/login", data=form, **extra)

    def test_locked_even_without_accounts(self):
        for path in ("/", "/?number=1001", "/calls/1", "/import", "/export.xlsx", "/export.xlsx?cmr=1"):
            for method in ("GET", "HEAD"):
                with self.subTest(path=path, method=method):
                    reply = self.client.request(method, path)
                    self.assertEqual((reply.status_code, reply.headers["location"]), (303, "/login"))
                    self.assertNotIn("content-disposition", reply.headers)
                    self.assertFalse(reply.content)
        self.assertEqual(self.client.post("/import").status_code, 401)
        self.assertEqual(self.client.get("/healthz").text, "ok")
        self.assertEqual(self.client.get("/style.css").status_code, 200)
        reply = self.submit()
        self.assertEqual(reply.status_code, 401)
        self.assertNotIn(self.password, reply.text)
        self.assertFalse(list_users(self.db))

    def test_login_csrf_logout_and_replay(self):
        add_user(self.db, "Alice", self.password)
        self.assertEqual(
            self.client.post(
                "/login", data={"username": "Alice", "password": self.password, "csrf": "fake"}
            ).status_code,
            403,
        )
        self.assertEqual(self.submit(headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.submit(password=secrets.token_urlsafe(24)).status_code, 401)
        response = self.submit()
        self.assertEqual(response.status_code, 303)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=strict", response.headers["set-cookie"])
        old = self.client.cookies["calllog_session"]
        for path in ("/", "/calls/1", "/import", "/export.xlsx"):
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get("/logout").status_code, 405)
        self.assertEqual(self.client.post("/logout", data={"csrf": "wrong"}).status_code, 403)
        form = self.client.get("/").text
        self.assertIn("Alice", form)
        self.assertEqual(self.client.post("/logout", data={"csrf": csrf(form)}).status_code, 303)
        self.assertNotIn("calllog_session", self.client.cookies)
        self.client.cookies.set("calllog_session", old)
        self.assertEqual(self.client.get("/").status_code, 303)

    def test_password_change_invalidates_sessions_and_form_tokens(self):
        add_user(self.db, "alice", self.password)
        self.submit()
        page = self.client.get("/import").text
        previous = re.search(r'name="token" value="([^"]+)"', page)[1]
        change_password(self.db, "alice", self.password)
        self.assertEqual(self.client.get("/calls/1").status_code, 303)
        self.submit()
        self.assertEqual(
            self.client.post(
                "/import", data={"token": previous}, files={"files": ("file", b"x")}
            ).status_code,
            403,
        )

    def test_form_limits_and_throttling(self):
        self.assertEqual(self.client.post("/login", data={"x": "a" * 4097}).status_code, 413)
        self.assertEqual(self.client.post("/login", data={"csrf": "x"}).status_code, 400)
        for _ in range(5):
            self.assertEqual(self.submit().status_code, 401)
        response = self.submit()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "60")

    def test_secure_cookie_mode(self):
        add_user(self.db, "alice", self.password)
        client = self.make_client(secure=True)
        response = self.submit(client=client)
        self.assertEqual(response.status_code, 303)
        self.assertIn("__Host-calllog_session", client.cookies)
        self.assertIn("Secure", response.headers["set-cookie"])
        self.assertEqual(client.get("/").status_code, 200)

    def test_demo_cannot_accept_real_uploads(self):
        client = self.make_client(demo=True)
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('href="/import', page.text)
        self.assertIn("Демонстрационные данные", page.text)
        self.assertEqual(client.get("/import").status_code, 403)
        self.assertEqual(client.post("/import").status_code, 403)
        self.assertEqual(client.post("/login").status_code, 403)

    def test_interactive_account_commands(self):
        def run(action, *args):
            output = StringIO()
            with (
                patch.dict(os.environ, CDR_DB=str(self.db)),
                patch.object(sys, "argv", ["calllog", action, *args]),
                patch("logging.basicConfig"),
                patch("os.umask"),
                patch("sys.stdin.isatty", return_value=True),
                patch("getpass.getpass", return_value=self.password),
                redirect_stdout(output),
            ):
                self.assertEqual(main(), 0)
            self.assertNotIn(self.password, output.getvalue())
            return output.getvalue()

        run("add-user", "alice")
        self.assertIn("alice", run("list-users"))
        self.assertEqual(self.submit().status_code, 303)
        run("passwd", "alice")
        self.assertEqual(self.client.get("/").status_code, 303)
        run("delete-user", "alice")
        self.assertEqual(run("list-users"), "")
