import errno
import hashlib
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

from .auth import initialize_auth
from .diagnostics import index_call, initialize_diagnostics, reconcile, store_cmr
from .formats import CallRecord, CmrRecord, InvalidCDR, parse_file
from .quality import loss_percent, report_grade

DEFAULT_COLLECTION = "Выгрузки CUCM"


class ImportCounts(NamedTuple):
    calls: int = 0
    cmrs: int = 0


@contextmanager
def connection(db):
    with closing(sqlite3.connect(db, timeout=30)) as conn:
        # The journal owns its schema and never attaches other databases.
        conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.row_factory = sqlite3.Row
        conn.create_function("loss_pct", 2, loss_percent, deterministic=True)
        conn.create_function("cmr_grade", 4, report_grade, deterministic=True)
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn


def initialize(db):
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with connection(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY,
                record_key TEXT NOT NULL UNIQUE,
                started INTEGER NOT NULL,
                caller TEXT NOT NULL,
                original TEXT NOT NULL,
                destination TEXT NOT NULL,
                connected INTEGER NOT NULL,
                duration INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS by_caller ON calls(caller, started);
            CREATE INDEX IF NOT EXISTS by_original ON calls(original, started);
            CREATE INDEX IF NOT EXISTS by_destination ON calls(destination, started);
            CREATE INDEX IF NOT EXISTS by_started ON calls(started);
            CREATE TABLE IF NOT EXISTS imports (
                digest TEXT PRIMARY KEY,
                imported_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
            );
            CREATE INDEX IF NOT EXISTS by_import_time ON imports(imported_at);
            CREATE TABLE IF NOT EXISTS sources (
                source TEXT PRIMARY KEY,
                stamp TEXT NOT NULL
            );
        """)

        # Extend databases created by the first release without rewriting their records.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(calls)")}
            for name, spec in (
                ("redirect", "TEXT NOT NULL DEFAULT ''"),
                ("has_connect_field", "INTEGER NOT NULL DEFAULT 1"),
                ("source_fields", "TEXT"),
                ("source_file", "TEXT NOT NULL DEFAULT ''"),
                ("collection", "TEXT NOT NULL DEFAULT 'Выгрузки CUCM'"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE calls ADD COLUMN {name} {spec}")
            conn.execute("CREATE INDEX IF NOT EXISTS by_redirect ON calls(redirect, started)")
            conn.execute("CREATE INDEX IF NOT EXISTS by_collection ON calls(collection, started)")
            for table in ("sources", "imports"):
                if "reader_version" not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN reader_version INTEGER NOT NULL DEFAULT 1")
            initialize_diagnostics(conn)
            initialize_auth(conn)


class FileChanged(Exception):
    pass


def file_stamp(stat):
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def already_seen(conn, source, stamp):
    return (
        conn.execute(
            "SELECT 1 FROM sources WHERE source=? AND stamp=? AND reader_version=2", (source, stamp)
        ).fetchone()
        is not None
    )


def _watch_opener(path, flags):
    # A previous lstat is insufficient if an upload is replaced before open.
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FileChanged(path) from exc
        raise


def _adopt_legacy_key(conn, call: CallRecord, filename, collection):
    """Claim at most one old file:name:line record for this occurrence."""
    prefix = f"file:{filename}:"
    previous = conn.execute(
        """
        SELECT id FROM calls
        WHERE record_key GLOB 'file:*'
          AND started=? AND caller=? AND original=? AND destination=? AND connected=? AND duration=?
          AND ((source_fields=? AND collection=?)
               OR (source_fields IS NULL AND substr(record_key, 1, ?)=?))
          AND NOT EXISTS (SELECT 1 FROM calls WHERE record_key=?)
        LIMIT 1
    """,
        (*call.core, call.source_fields, collection, len(prefix), prefix, call.record_key),
    ).fetchone()
    if previous:
        conn.execute("UPDATE calls SET record_key=? WHERE id=?", (call.record_key, previous["id"]))


def _store_call(conn, call: CallRecord, filename, collection, groups):
    if call.record_key.startswith("native:"):
        _adopt_legacy_key(conn, call, filename, collection)
    cursor = conn.execute(
        """
        INSERT INTO calls(record_key, started, caller, original, destination, connected, duration,
                          redirect, has_connect_field, source_fields, source_file, collection)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(record_key) DO NOTHING
    """,
        (*call, filename, collection),
    )
    if cursor.rowcount:
        key = index_call(conn, cursor.lastrowid, collection, call.source_fields)
        if key:
            groups.add(key)
        return 1
    if call.record_key.startswith("pkid:"):
        # Optional Cisco fields vary between exports of the same leg.
        original = conn.execute(
            """
            SELECT started, caller, original, destination, connected, duration
            FROM calls WHERE record_key=?
        """,
            (call.record_key,),
        ).fetchone()
        if tuple(original) != call.core:
            raise InvalidCDR("одному pkid соответствуют разные номера, время или длительность вызова")
    enriched = conn.execute(
        """UPDATE calls SET redirect=?, has_connect_field=?, source_fields=?,
                    source_file=?, collection=? WHERE record_key=? AND source_fields IS NULL RETURNING id""",
        (call.redirect, call.has_connect_field, call.source_fields, filename, collection, call.record_key),
    ).fetchone()
    if enriched:
        key = index_call(conn, enriched["id"], collection, call.source_fields)
        if key:
            groups.add(key)
    return 0


def import_file(db, path, **options):
    """Return the number of new records across both file formats."""
    return sum(import_batch(db, path, **options))


def import_batch(
    db, path, *, source=None, stamp=None, collection=DEFAULT_COLLECTION, report_zone=None, native_only=False
):
    """Commit the source receipt and its records together, including for a replay."""
    path = Path(path)
    watched = source is None and stamp is not None
    source = source or str(path.resolve())
    with open(path, "rb", opener=_watch_opener if watched else None) as raw, connection(db) as conn, conn:
        before = file_stamp(os.fstat(raw.fileno()))
        if watched and stamp != before:
            raise FileChanged(path.name)
        stamp = stamp or before
        if collection != DEFAULT_COLLECTION:
            stamp = f"{stamp}:{collection}"
        if already_seen(conn, source, stamp):
            return ImportCounts()
        checksum = hashlib.file_digest(raw, "sha256").hexdigest()
        # A diagnostic file can be submitted again for the correct collection
        # if a previous upload was assigned to a different source.
        cmr_digest = f"cmr:{collection}:{checksum}"
        raw.seek(0)
        conn.execute("BEGIN IMMEDIATE")
        calls = cmrs = 0
        if not conn.execute(
            "SELECT 1 FROM imports WHERE digest IN (?, ?) AND reader_version=2", (checksum, cmr_digest)
        ).fetchone():
            name = Path(source).name
            zone = report_zone or ZoneInfo("Europe/Moscow")
            groups = set()
            for record in parse_file(raw, name, collection, zone, native_only):
                if isinstance(record, CmrRecord):
                    checksum = cmr_digest
                    key = store_cmr(conn, record, name, collection)
                    if key:
                        groups.add(key)
                        cmrs += 1
                else:
                    calls += _store_call(conn, record, name, collection, groups)
            reconcile(conn, groups)
            conn.execute(
                """INSERT INTO imports(digest,reader_version) VALUES (?,2)
                            ON CONFLICT(digest) DO UPDATE SET reader_version=2""",
                (checksum,),
            )
        if before != file_stamp(path.stat(follow_symlinks=not watched)):
            raise FileChanged(path.name)
        conn.execute(
            "INSERT OR REPLACE INTO sources(source, stamp, reader_version) VALUES (?,?,2)", (source, stamp)
        )
        return ImportCounts(calls, cmrs)


PAGE_SIZE = 50


# Correlated lookups use cmr_call. Normal pages only read measurements for
# visible calls. Each maximum may come from a different side of the call.
_METRIC_SQL = {
    "loss": "loss_pct(lost,received)",
    "jitter": "jitter",
    "latency": "latency",
}
_GRADE = "COALESCE((SELECT max(cmr_grade(lost,received,jitter,latency)) FROM cmrs WHERE call_id=calls.id),0)"
_METRIC_COLUMNS = ", ".join(
    f"(SELECT max({expr}) FROM cmrs WHERE call_id=calls.id) AS {name}" for name, expr in _METRIC_SQL.items()
)


def select_calls(number, direction, since, until, collection=None, *, cmr=False, level=None, limits=None):
    where, params = [], []
    if number:
        parties = {
            "in": ("original", "destination", "redirect"),
            "out": ("caller",),
            "all": ("caller", "original", "destination", "redirect"),
        }[direction]
        where.append("(" + " OR ".join(f"{field}=?" for field in parties) + ")")
        params.extend([number] * len(parties))
    for op, value in ((">=", since), ("<", until)):
        if value is not None:
            where.append(f"started {op} ?")
            params.append(value)
    if collection is not None:
        where.append("collection=?")
        params.append(collection)
    if cmr:
        where.append("EXISTS (SELECT 1 FROM cmrs WHERE cmrs.call_id=calls.id)")
    if level is not None:
        where.append(f"{_GRADE} = ?")
        params.append(level)
    for name, bound in (limits or {}).items():
        expr = _METRIC_SQL[name]
        where.append(f"EXISTS (SELECT 1 FROM cmrs WHERE call_id=calls.id AND {expr} >= ?)")
        params.append(bound)
    clause = "WHERE " + " AND ".join(where) if where else ""
    return CallSelection(clause, params)


class CallSelection:
    """A single predicate and ordering for both the journal and the Excel cursor."""

    def __init__(self, clause, params):
        self.clause = clause
        self.params = params

    def rows(self, conn, *, page=None):
        query = f"""SELECT id, started, caller, original, destination, connected,
                           duration, redirect, has_connect_field, collection,
                           {_GRADE} AS grade, {_METRIC_COLUMNS},
                           (SELECT count(*) FROM cmrs WHERE cmrs.call_id=calls.id) AS cmr_count
                    FROM calls {self.clause} ORDER BY started DESC, id DESC"""
        if page is None:
            return conn.execute(query, self.params)
        return conn.execute(query + " LIMIT ? OFFSET ?", [*self.params, PAGE_SIZE, (page - 1) * PAGE_SIZE])

    def page(self, conn, page):
        total = conn.execute(f"SELECT count(*) FROM calls {self.clause}", self.params).fetchone()[0]
        page = min(page, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
        return total, page, self.rows(conn, page=page).fetchall()


def get_call(conn, call_id):
    return conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
