"""Run inside each CI image. Only the seed phase may create users or load initial data."""

import hashlib
import json
import re
import secrets
import sys
from contextlib import closing
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode

from openpyxl import load_workbook

from calllog import auth
from calllog.__main__ import SAMPLE, SAMPLE_CMR
from calllog.store import connection, import_batch

DB = Path("/data/calls.sqlite3")
MARKER = DB.parent / "inbox" / "ci-marker.part"
USERS = ("ci-operator", "ci-reviewer")
EXPECTED_ROWS = {"calls": 10, "call_keys": 10, "cmrs": 9, "imports": 2, "sources": 2, "accounts": 2}


def snapshot(db, marker):
    """Compare persisted rows, including original hashes, before any new sign-in."""
    queries = {
        "calls": "SELECT * FROM calls ORDER BY id",
        "call_keys": "SELECT * FROM call_keys ORDER BY call_id",
        "cmrs": "SELECT * FROM cmrs ORDER BY id",
        "imports": "SELECT * FROM imports ORDER BY digest",
        "sources": "SELECT * FROM sources ORDER BY source",
        "accounts": "SELECT username, password_hash FROM auth_users ORDER BY username",
    }
    state = {"inbox": hashlib.sha256(marker.read_bytes()).hexdigest()}
    with connection(db) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "SQLite integrity"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall(), "SQLite foreign keys"
        stats = conn.execute("SELECT count(*), count(call_id), count(DISTINCT call_id) FROM cmrs")
        assert tuple(stats.fetchone()) == (9, 9, 7), "CMR associations"
        for key, query in queries.items():
            rows = [tuple(row) for row in conn.execute(query)]
            assert len(rows) == EXPECTED_ROWS[key], f"unexpected row count in {key}"
            state[key] = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
            if key == "accounts":
                assert tuple(row[0] for row in rows) == USERS, "account list"
    return state


def compare(expected, actual):
    changed = [key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key)]
    if changed:
        raise AssertionError("Unexpected change in " + ", ".join(sorted(changed)))


def request(cookies, path, status=200, form=None):
    headers = {"Cookie": "; ".join(f"{k}={v.value}" for k, v in cookies.items() if v.value)}
    if form:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    with closing(HTTPConnection("127.0.0.1", 8080, timeout=10)) as client:
        client.request("POST" if form else "GET", path, urlencode(form) if form else None, headers)
        response = client.getresponse()
        assert response.status == status, f"{path} returned {response.status}, expected {status}"
        for key, value in response.getheaders():
            if key.lower() == "set-cookie":
                cookies.load(value)
        return response.read()


def csrf(html):
    return re.search(r'name="csrf" value="([^"]+)"', html.decode())[1]


def verify_portal(username, password):
    cookies = SimpleCookie()
    request(cookies, "/", 303)
    form = {"username": username, "password": password, "csrf": csrf(request(cookies, "/login"))}
    request(cookies, "/login", 303, form)
    journal = request(cookies, "/")
    assert "Найдено записей: 10<" in journal.decode() and username in journal.decode(), "journal"
    assert "Вызов № 10" in request(cookies, "/calls/10").decode(), "call detail"
    for query, expected in (("", list(range(10, 0, -1))), ("?quality=poor", [10, 8])):
        file = BytesIO(request(cookies, "/export.xlsx" + query))
        with closing(load_workbook(file, read_only=True)) as book:
            header, *rows = book["Вызовы"].values
            assert header[-1] == "ID записи"
            assert [row[-1] for row in rows] == expected, "export " + query
            first = dict(zip(header, rows[0], strict=True))
            assert (first["Кто звонил"], first["Кому звонили"]) == ("1002", "1001")
            assert first["Длительность, с"] == 57 and first["Качество связи"] == "Плохое"
    request(cookies, "/logout", 303, {"csrf": csrf(journal)})
    request(cookies, "/", 303)


def seed(db, marker, accounts):
    with connection(db) as conn:
        for table in ("auth_users", "calls", "cmrs", "imports", "sources"):
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise RuntimeError("The upgrade test requires a fresh volume")
    with marker.open("xb") as file:
        file.write(secrets.token_bytes(32))
    for username, password in accounts.items():
        auth.add_user(db, username, password)
    for sample in (SAMPLE, SAMPLE_CMR):
        import_batch(db, sample)


def main(phase):
    if phase not in ("seed", "upgrade", "restore") or not DB.is_file() or not __debug__:
        raise RuntimeError("Expected a running Lesorub CI installation with assertions enabled")
    passwords = input().split()
    assert len(set(passwords)) == len(passwords) == len(USERS)
    accounts = dict(zip(USERS, passwords, strict=True))
    if phase == "seed":
        seed(DB, MARKER, accounts)
    state = snapshot(DB, MARKER)
    if phase != "seed":
        compare(json.loads(input()), state)
    for username, password in accounts.items():
        verify_portal(username, password)
    if phase == "seed":
        print(json.dumps(state))
    elif phase == "upgrade":
        # A new image may change file metadata (sources.stamp), not the imported content.
        for sample in (SAMPLE, SAMPLE_CMR):
            assert tuple(import_batch(DB, sample)) == (0, 0), "duplicate import"
        replay = snapshot(DB, MARKER)
        for key in ("calls", "call_keys", "cmrs", "imports"):
            assert state[key] == replay[key], "replay changed " + key
    print(f"{phase}: 10 calls, 9 CMRs, 2 logins, detail and Excel verified", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1])
