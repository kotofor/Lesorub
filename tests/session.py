"""Exercise the same HTTP login flow as a browser for journal tests."""

import re
import secrets
from contextlib import contextmanager

from starlette.testclient import TestClient

from calllog.auth import add_user


def csrf(text):
    return re.search(r'name="csrf" value="([^"]+)"', text)[1]


@contextmanager
def logged_in(app, db):
    name = "test-" + secrets.token_hex(5)
    password = secrets.token_urlsafe(24)
    add_user(db, name, password)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.post(
            "/login",
            follow_redirects=False,
            data={"username": name, "password": password, "csrf": csrf(client.get("/login").text)},
        )
        if response.status_code != 303:
            raise AssertionError(f"Unexpected sign-in result {response.status_code}")
        yield client
