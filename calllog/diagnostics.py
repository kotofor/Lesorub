"""Correlate CUCM diagnostics without changing the number of journal entries."""

import json

from .formats import InvalidCDR, cmr_fields, cmr_name


def _fields(raw):
    try:
        values = json.loads(raw or "{}")
    except ValueError, RecursionError:
        return {}
    if not isinstance(values, dict):
        return {}
    return {cmr_name(k): str(v).strip() for k, v in values.items() if v is not None}


def _cmr_content(fields):
    normalized = dict(cmr_fields(fields, {k: k for k in fields}))
    normalized["pkid"] = normalized["pkid"].lower()
    return normalized


def _id(value):
    if value and len(value) <= 12 and value.isascii() and value.isdecimal():
        return int(value) or None
    return None


def _key(fields, collection):
    return (
        collection,
        _id(fields.get("globalcallidcallmanagerid")),
        _id(fields.get("globalcallidcallid")),
    )


def initialize_diagnostics(conn):
    # Run the backfill only on the first upgrade, in the schema transaction.
    new = not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='call_keys'").fetchone()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS call_keys (
            call_id INTEGER PRIMARY KEY REFERENCES calls(id),
            collection TEXT NOT NULL, manager INTEGER NOT NULL, global_id INTEGER NOT NULL,
            cluster TEXT NOT NULL, orig_leg INTEGER, dest_leg INTEGER,
            orig_device TEXT NOT NULL, dest_device TEXT NOT NULL, ended INTEGER
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS call_group ON call_keys(collection, manager, global_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cmrs (
            id INTEGER PRIMARY KEY, record_key TEXT NOT NULL,
            collection TEXT NOT NULL, manager INTEGER NOT NULL, global_id INTEGER NOT NULL,
            cluster TEXT NOT NULL, leg INTEGER, reported INTEGER, device TEXT NOT NULL,
            sent INTEGER, received INTEGER, lost INTEGER, jitter INTEGER, latency INTEGER,
            source_file TEXT NOT NULL, source_fields TEXT NOT NULL,
            call_id INTEGER REFERENCES calls(id), side TEXT, reason TEXT NOT NULL DEFAULT 'waiting',
            UNIQUE(collection, record_key)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS cmr_group ON cmrs(collection, manager, global_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS cmr_call ON cmrs(call_id, reported)")
    if new:
        for row in conn.execute(
            "SELECT id, collection, source_fields FROM calls WHERE source_fields IS NOT NULL"
        ):
            index_call(conn, row["id"], row["collection"], row["source_fields"])


def index_call(conn, call_id, collection, raw):
    fields = _fields(raw)
    key = _key(fields, collection)
    if None in key:
        return None
    conn.execute(
        """
        INSERT INTO call_keys(call_id, collection, manager, global_id, cluster,
                              orig_leg, dest_leg, orig_device, dest_device, ended)
        VALUES(?,?,?,?,?,?,?,?,?,?)
    """,
        (
            call_id,
            *key,
            fields.get("globalcallidclusterid", "").casefold(),
            _id(fields.get("origlegcallidentifier") or fields.get("origlegidentifier")),
            _id(fields.get("destlegidentifier") or fields.get("destlegcallidentifier")),
            fields.get("origdevicename", "").casefold(),
            fields.get("destdevicename", "").casefold(),
            _id(fields.get("datetimedisconnect")),
        ),
    )
    return key


def store_cmr(conn, record, filename, collection):
    fields = _fields(record.source_fields)
    key = _key(fields, collection)
    metrics = [
        int(fields[k]) if fields.get(k) else None
        for k in ("numberpacketssent", "numberpacketsreceived", "numberpacketslost", "jitter", "latency")
    ]
    saved = conn.execute(
        """
        INSERT INTO cmrs(record_key, collection, manager, global_id, cluster, leg, reported, device,
                         sent, received, lost, jitter, latency, source_file, source_fields)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(collection,record_key) DO NOTHING
    """,
        (
            record.record_key,
            *key,
            fields.get("globalcallidclusterid", "").casefold(),
            _id(fields.get("callidentifier") or fields.get("origlegcallidentifier")),
            _id(fields.get("datetimestamp")),
            fields.get("devicename", "").casefold(),
            *metrics,
            filename,
            record.source_fields,
        ),
    )
    if saved.rowcount:
        return key
    if record.record_key.startswith("cmr:"):
        return None
    old = conn.execute(
        "SELECT source_fields FROM cmrs WHERE collection=? AND record_key=?", (collection, record.record_key)
    ).fetchone()
    if _cmr_content(_fields(old[0])) != _cmr_content(fields):
        raise InvalidCDR("одному pkid соответствуют разные диагностические записи CMR")
    return None


def _side(call, report):
    leg, device = report["leg"], report["device"]
    sides = ["orig", "dest"]
    if leg and (call["orig_leg"] or call["dest_leg"]):
        sides = [side for side in sides if call[side + "_leg"] == leg]
        if not sides:
            return None
    if len(sides) == 1:
        return sides[0]
    if device:
        matches = [side for side in sides if call[side + "_device"] == device]
        if len(matches) == 1:
            return matches[0]
        if not matches and all(call[side + "_device"] for side in sides):
            return None
    return "unknown"


def _match(candidates, report):
    # A phone may report more than once, for example after hold/resume.
    # Do not choose the nearest call by directory number or by timestamp.
    hits = []
    for call in candidates:
        if report["cluster"] and call["cluster"] and report["cluster"] != call["cluster"]:
            continue
        side = _side(call, report)
        if side is None:
            continue
        stamp = report["reported"]
        end = call["ended"] or (call["connected"] and call["connected"] + call["duration"])
        # dateTimeStamp is the approximate time of the report. Allow for clock skew
        # but reject unrelated uses of the same IDs after a restart.
        if stamp and (stamp < call["started"] - 300 or (end and stamp > end + 300)):
            continue
        hits.append((call["call_id"], side))
    if len(hits) == 1:
        return *hits[0], "linked"
    return None, None, "ambiguous" if hits else "waiting"


def reconcile(conn, groups):
    # Reconsider even previously linked reports: a late second leg may make
    # an earlier match ambiguous. The result must not depend on file order.
    for key in groups:
        calls = conn.execute(
            """
            SELECT k.*, c.started, c.connected, c.duration FROM call_keys AS k
            JOIN calls AS c ON c.id=k.call_id
            WHERE k.collection=? AND k.manager=? AND k.global_id=?
        """,
            key,
        ).fetchall()
        reports = conn.execute(
            """
            SELECT id, cluster, leg, device, reported, call_id, side, reason FROM cmrs
            WHERE collection=? AND manager=? AND global_id=?
        """,
            key,
        ).fetchall()
        for report in reports:
            result = _match(calls, report)
            if result != (report["call_id"], report["side"], report["reason"]):
                conn.execute(
                    "UPDATE cmrs SET call_id=?, side=?, reason=? WHERE id=?", (*result, report["id"])
                )


def reports_for_call(conn, call_id):
    return conn.execute(
        """
        SELECT * FROM cmrs WHERE call_id=?
        ORDER BY CASE side WHEN 'orig' THEN 0 WHEN 'dest' THEN 1 ELSE 2 END, reported, id
    """,
        (call_id,),
    ).fetchall()
