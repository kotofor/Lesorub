"""Local accounts and revocable server-side sessions for the call journal."""

import hashlib
import re
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

SESSION_SECONDS = 8 * 3600
MAX_SESSIONS = 5
_USERNAME = re.compile(r"[a-zA-Z0-9._-]{1,64}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_HASHER = PasswordHasher()
# Verify one Argon2id hash even when there is no corresponding account.
_DUMMY_HASH = _HASHER.hash(secrets.token_urlsafe(32))


def _connection(db):
    # store imports our schema initializer at module load time.
    from .store import connection

    return connection(db)


def initialize_auth(conn):
    """Run inside the caller's schema migration transaction."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auth_users (
            username TEXT COLLATE NOCASE PRIMARY KEY NOT NULL,
            password_hash TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auth_sessions (
            id INTEGER PRIMARY KEY,
            digest BLOB UNIQUE NOT NULL,
            username TEXT COLLATE NOCASE NOT NULL REFERENCES auth_users(username) ON DELETE CASCADE,
            expires INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS session_owner ON auth_sessions(username, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS session_expiry ON auth_sessions(expires)")


def _validate_username(username):
    if not isinstance(username, str) or not _USERNAME.fullmatch(username):
        raise ValueError(
            "Логин должен содержать от 1 до 64 латинских букв, цифр, точек, дефисов или подчёркиваний."
        )


def _hash_password(password):
    if not isinstance(password, str) or not 15 <= len(password) <= 256:
        raise ValueError("Пароль должен содержать от 15 до 256 символов.")
    try:
        return _HASHER.hash(password)
    except UnicodeEncodeError:
        raise ValueError("Для пароля нужны символы в кодировке UTF-8.") from None


def add_user(db, username, password):
    _validate_username(username)
    encoded = _hash_password(password)
    with _connection(db) as conn, conn:
        result = conn.execute(
            "INSERT INTO auth_users(username, password_hash) VALUES(?, ?) ON CONFLICT(username) DO NOTHING",
            (username, encoded),
        )
        if not result.rowcount:
            raise ValueError("Такой пользователь уже существует.")


def change_password(db, username, password):
    _validate_username(username)
    encoded = _hash_password(password)
    with _connection(db) as conn, conn:
        result = conn.execute("UPDATE auth_users SET password_hash=? WHERE username=?", (encoded, username))
        if not result.rowcount:
            raise ValueError("Пользователь не найден.")
        conn.execute("DELETE FROM auth_sessions WHERE username=?", (username,))


def delete_user(db, username):
    _validate_username(username)
    with _connection(db) as conn, conn:
        if not conn.execute("DELETE FROM auth_users WHERE username=?", (username,)).rowcount:
            raise ValueError("Пользователь не найден.")


def list_users(db):
    with _connection(db) as conn:
        return [row[0] for row in conn.execute("SELECT username FROM auth_users ORDER BY username")]


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).digest()


def login(db, username, password):
    """Return a fresh opaque session token or None on invalid credentials."""
    if not isinstance(username, str) or not _USERNAME.fullmatch(username):
        return None
    if not isinstance(password, str) or not 15 <= len(password) <= 256:
        return None
    with _connection(db) as conn, conn:
        row = conn.execute(
            "SELECT username, password_hash FROM auth_users WHERE username=?", (username,)
        ).fetchone()
        encoded = row["password_hash"] if row else _DUMMY_HASH
        try:
            _HASHER.verify(encoded, password)
        except InvalidHashError, VerificationError, UnicodeEncodeError:
            return None
        if not row:
            return None
        replacement = _HASHER.hash(password) if _HASHER.check_needs_rehash(encoded) else None
        # Do the expensive work outside the write transaction, then ensure the
        # account wasn't deleted or its password changed during verification.
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM auth_users WHERE username=? AND password_hash=?", (username, encoded)
        ).fetchone():
            return None
        if replacement:
            conn.execute("UPDATE auth_users SET password_hash=? WHERE username=?", (replacement, username))
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        conn.execute("DELETE FROM auth_sessions WHERE expires<=?", (now,))
        conn.execute(
            "INSERT INTO auth_sessions(digest, username, expires) VALUES(?,?,?)",
            (_digest(token), row["username"], now + SESSION_SECONDS),
        )
        conn.execute(
            """DELETE FROM auth_sessions WHERE id IN (
                   SELECT id FROM auth_sessions WHERE username=? ORDER BY id DESC LIMIT -1 OFFSET ?
               )""",
            (username, MAX_SESSIONS),
        )
        return token


def current_user(db, token):
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return None
    with _connection(db) as conn:
        row = conn.execute(
            "SELECT username FROM auth_sessions WHERE digest=? AND expires>?",
            (_digest(token), int(time.time())),
        ).fetchone()
        return row[0] if row else None


def logout(db, token):
    if isinstance(token, str) and _TOKEN.fullmatch(token):
        with _connection(db) as conn, conn:
            conn.execute("DELETE FROM auth_sessions WHERE digest=?", (_digest(token),))
