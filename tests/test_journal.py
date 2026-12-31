import csv
import hashlib
import json
import os
import re
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from unittest.mock import patch
from zoneinfo import ZoneInfo

from openpyxl import Workbook

from calllog.__main__ import SAMPLE, build_app
from calllog.collector import SftpSource, scan
from calllog.store import InvalidCDR, connection, file_stamp, import_file, initialize
from tests.session import logged_in


class JournalTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "calls.db"
        initialize(self.db)
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        app = build_app(self.db, ZoneInfo("Europe/Moscow"), re.compile("[0-9]{4}"))
        self.client = self.enterContext(logged_in(app, self.db))

    def page(self, query):
        response = self.client.get("/?" + query)
        return f"{response.status_code} {response.reason_phrase}", response.text

    def test_http_routes_and_private_content(self):
        response = self.client.get("/")
        self.assertIn("<title>Журнал вызовов · Lesorub</title>", response.text)
        self.assertIn("Lesorub</a>", response.text)
        self.assertIn("Ожидаем первую выгрузку", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        self.assertEqual(self.client.head("/").content, b"")
        self.assertEqual(self.client.get("/style.css").headers["content-type"], "text/css; charset=utf-8")
        self.assertEqual(self.client.get("/var/calls.sqlite3").status_code, 404)
        self.assertEqual(self.client.post("/").status_code, 405)
        self.assertEqual(self.client.get("/?" + "x=1&" * 10 + "y=1").status_code, 400)

    def test_template_escapes_data_and_retains_a_missing_collection(self):
        import_file(self.db, SAMPLE, collection='A <script> & "B"')
        with connection(self.db) as conn, conn:
            conn.execute("UPDATE calls SET caller='<script>alert(1)</script>'")
        overview = self.client.get("/?overview=1")
        self.assertNotIn("<script>", overview.text)
        self.assertIn("A &lt;script&gt; &amp;", overview.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", overview.text)
        missing = self.client.get("/", params={"collection": "Old <branch>"})
        self.assertIn("selected>Old &lt;branch&gt; (недоступен)", missing.text)
        self.assertIn("Найдено записей: 0<", missing.text)

    def test_replayed_file_and_overlapping_exports(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            counts = list(pool.map(lambda _: import_file(self.db, SAMPLE), range(2)))
        self.assertEqual(sorted(counts), [0, 10])
        copy = self.root / "cdr_copy.csv"
        shutil.copyfile(SAMPLE, copy)
        self.assertEqual(import_file(self.db, copy), 0)
        lines = copy.read_text().splitlines()
        copy.write_text("\n".join(lines[:5]) + "\n")
        self.assertEqual(import_file(self.db, copy), 0)
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM calls").fetchone()[0], 10)

    def test_failed_file_rolls_back_and_can_be_retried(self):
        path = self.inbox / "cdr_retry"
        path.write_bytes(SAMPLE.read_bytes() + b"1,bad\n")
        with self.assertRaisesRegex(InvalidCDR, "строка 13"):
            import_file(self.db, path)
        with connection(self.db) as conn:
            for table in ("calls", "imports", "sources"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        shutil.copyfile(SAMPLE, path)
        self.assertEqual(import_file(self.db, path), 10)

    def test_filter_directions_and_redirects(self):
        import_file(self.db, SAMPLE)
        for query, count in (
            ("number=1001", 9),
            ("number=1001&direction=in", 5),
            ("number=1001&direction=out", 4),
            ("number=1100&direction=in", 1),
            ("number=0210", 2),
            ("number=9999", 0),
        ):
            with self.subTest(query=query):
                status, html = self.page(query)
                self.assertTrue(status.startswith("200"))
                self.assertIn(f"Найдено записей: {count}<", html)
        _, html = self.page("number=1100")
        self.assertIn("Переадресован на 1001", html)
        self.assertIn("11:15:00", html)
        self.assertIn("1:31", html)
        self.assertEqual(self.page("number=%2B12025550142")[0], "400 Bad Request")
        self.assertEqual(self.page("number=1001&since=2026-12-01&until=2026-11-01")[0], "400 Bad Request")

    def test_all_subscribers_in_time_order_across_pages(self):
        start = int(datetime(2026, 11, 24, tzinfo=UTC).timestamp())
        with connection(self.db) as conn, conn:
            for i in range(54):
                # Insert out of chronological order and put equal timestamps on a page boundary.
                ts = start + (i % 3) * 86400
                caller = "" if i == 0 else str(1000 + i)
                conn.execute(
                    """INSERT INTO calls(record_key, started, caller, original, destination,
                                                  connected, duration, collection) VALUES (?,?,?,?,?,?,?,?)""",
                    (str(i), ts, caller, str(2000 + i), "", 0, 0, "A" if i % 2 else "B"),
                )
        expected = [str(2000 + i) for i in sorted(range(54), key=lambda i: (i % 3, i), reverse=True)]
        for query in ("", "number=", "number=+++&direction=in"):
            status, html = self.page(query)
            self.assertEqual(status, "200 OK")
            self.assertIn("Вызовы всех абонентов", html)
            self.assertIn("Найдено записей: 54<", html)
            self.assertNotIn('data-label="Направление"', html)
            self.assertEqual(re.findall(r'<td data-label="Кому звонили">(\d+)</td>', html), expected[:50])
        _, second = self.page("page=2")
        self.assertEqual(re.findall(r'<td data-label="Кому звонили">(\d+)</td>', second), expected[50:])
        _, filtered = self.page("collection=A&since=2026-11-25&until=2026-11-25")
        self.assertIn("Найдено записей: 9<", filtered)

    def test_local_day_boundaries_pagination_and_zero_duration(self):
        start = int(datetime(2026, 11, 23, 21, tzinfo=UTC).timestamp())
        with connection(self.db) as conn, conn:
            for i, t in enumerate([start - 1] + [start] * 50 + [start + 86399, start + 86400]):
                conn.execute(
                    "INSERT INTO calls(record_key,started,caller,original,destination,connected,duration) VALUES (?,?,?,?,?,?,?)",
                    (str(i), t, "1001", str(i), "", start + 2, 0),
                )
        base = "number=1001&since=2026-11-24&until=2026-11-24"
        _, first = self.page(base)
        self.assertIn("Найдено записей: 51<", first)
        self.assertEqual(first.count('class="status">С ответом'), 50)
        self.assertIn("23:59:59", first)
        _, second = self.page(base + "&page=2")
        self.assertEqual(second.count('class="status">С ответом'), 1)
        self.assertIn("00:00:00", second)

    def test_csv_with_bom_reordered_fields_no_type_row_or_pkid(self):
        with SAMPLE.open(newline="") as source:
            header, _, first, *_ = csv.reader(source)
        pairs = list(reversed([(h, v) for h, v in zip(header, first) if h != "pkid"]))
        path = self.inbox / "cdr_csv"
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            keys, values = zip(*pairs)
            w.writerow((*keys, "comment"))
            for _ in range(2):
                w.writerow((*values, 'текст, "в кавычках"'))
        self.assertEqual(import_file(self.db, path), 2)

    def test_watcher_skips_unrelated_and_unfinished_and_recovers(self):
        for name in (
            "other_ignore",
            "cmr_upload.part",
            "cdr_upload.part",
            "cdr_bad",
            "cdr_ready",
            "cdr_recent",
        ):
            path = self.inbox / name
            path.write_bytes(SAMPLE.read_bytes() if name.startswith("cdr_r") else b"bad")
            if name != "cdr_recent":
                os.utime(path, (1000, 1000))
        with self.assertLogs("calllog.collector", level="ERROR"):
            report = scan(self.db, self.inbox)
        self.assertEqual((report.added, report.errors, report.pending), (10, 1, 1))
        shutil.copyfile(SAMPLE, self.inbox / "cdr_bad")
        os.utime(self.inbox / "cdr_bad", (1100, 1100))
        report = scan(self.db, self.inbox)
        self.assertEqual((report.added, report.errors), (0, 0))

    def test_collector_retries_after_failure_and_stops_with_app(self):
        path = self.inbox / SAMPLE.name
        shutil.copyfile(SAMPLE, path)
        os.utime(path, (1000, 1000))
        imported = Event()
        stops = []

        def unreliable_scan(*args, stop):
            stops.append(stop)
            if len(stops) == 1:
                raise OSError("временная ошибка чтения")
            report = scan(*args, stop=stop)
            if report.added:
                imported.set()
            return report

        app = build_app(self.db, ZoneInfo("Europe/Moscow"), re.compile("[0-9]{4}"), self.inbox, interval=0.01)
        with (
            patch("calllog.__main__.scan", unreliable_scan),
            self.assertLogs("calllog", level="ERROR") as logs,
            logged_in(app, self.db) as client,
        ):
            self.assertTrue(imported.wait(5))
            self.assertIn("Найдено записей: 10<", client.get("/").text)
        self.assertIn("временная ошибка чтения", logs.output[0])
        self.assertTrue(stops[-1].is_set())

    def test_sftp_against_openssh_subsystem(self):
        servers = [
            Path(p)
            for p in (
                "/usr/libexec/sftp-server",
                "/usr/lib/ssh/sftp-server",
                "/usr/lib/openssh/sftp-server",
                "/usr/libexec/openssh/sftp-server",
            )
        ]
        server = next((p for p in servers if p.exists()), None)
        if not server or not shutil.which("sftp"):
            self.skipTest("требуется подсистема OpenSSH SFTP")
        remote_dir = self.root / "remote files"
        remote_dir.mkdir()
        path = remote_dir / SAMPLE.name
        shutil.copyfile(SAMPLE, path)
        os.utime(path, (1000, 1000))
        remote = SftpSource("test", str(remote_dir), ["sftp", "-D", str(server), "-b", "-", "local"])
        first = scan(self.db, self.inbox, remote)
        self.assertEqual((first.added, first.errors), (10, 0))
        second = scan(self.db, self.inbox, remote)
        self.assertEqual((second.added, second.errors), (0, 0))
        self.assertTrue(path.is_file())

    def test_archival_report_preserves_multiplicity_time_and_unknown_answers(self):
        path = self.root / "report.cvs"
        header = (
            "Дата и время вызова;Кто звонил;originalCalledPartyNumber;finalCalledPartyNumber;"
            "lastRedirectDn;Продолжительность;globalCallID\n"
        )
        first = "2016-10-13 00:04:00;0100;0200;0300;0400;0:00:00;42\n"
        second = first.replace("0:00:00", "0:01:35")
        path.write_text(header + first * 2 + second)
        self.assertEqual(import_file(self.db, path, collection="A"), 3)
        path.write_text(header + second + first * 2)
        self.assertEqual(import_file(self.db, path, collection="A"), 0)
        with connection(self.db) as conn:
            r = conn.execute("SELECT * FROM calls ORDER BY id").fetchone()
            self.assertEqual(json.loads(r["source_fields"])["globalCallID"], "42")
            self.assertEqual(
                datetime.fromtimestamp(r["started"], UTC).isoformat(), "2016-10-12T21:04:00+00:00"
            )
        status, html = self.page("number=0400&direction=in&collection=A")
        self.assertEqual(status, "200 OK")
        self.assertEqual(html.count("Ответ неизвестен"), 2)
        self.assertEqual(html.count('class="status">С ответом'), 1)
        self.assertIn("Переадресация с 0400", html)
        self.assertIn("Найдено записей: 0<", self.page("number=0400&collection=B")[1])

    def test_formatted_workbook_uses_original_values(self):
        book = Workbook()
        sheet = book.active
        sheet.append(
            [
                "dateTimeOrigination",
                "dateTimeConnect",
                "dateTimeDisconnect",
                "duration",
                "callingPartyNumber",
                "originalCalledPartyNumber",
                "finalCalledPartyNumber",
                "lastRedirectDn",
                "Дата",
            ]
        )
        sheet.append([1500000000, 1500000001, 1500000001, 0, "0100", 2000, 3000, 4000, "=1"])
        sheet["A20"].number_format = "0"
        path = self.root / "old.xlsx"
        book.save(path)
        self.assertEqual(import_file(self.db, path, collection="Archive"), 1)
        self.assertIn('class="status">С ответом', self.page("number=0100")[1])
        with connection(self.db) as conn:
            fields = json.loads(conn.execute("SELECT source_fields FROM calls").fetchone()[0])
            self.assertEqual(fields["dateTimeDisconnect"], "1500000001")
            self.assertNotIn("Дата", fields)

    def test_upgrade_recovers_original_fields_from_already_imported_file(self):
        db = self.root / "old.db"
        with connection(db) as conn, conn:
            conn.executescript("""
                CREATE TABLE calls(id INTEGER PRIMARY KEY, record_key TEXT UNIQUE, started INTEGER,
                    caller TEXT, original TEXT, destination TEXT, connected INTEGER, duration INTEGER);
                CREATE TABLE imports(digest TEXT PRIMARY KEY, imported_at INTEGER DEFAULT 0);
                CREATE TABLE sources(source TEXT PRIMARY KEY, stamp TEXT);
            """)
            digest = hashlib.sha256(SAMPLE.read_bytes()).hexdigest()
            conn.execute("INSERT INTO imports(digest) VALUES (?)", (digest,))
            conn.execute("INSERT INTO sources VALUES (?,?)", (str(SAMPLE), file_stamp(SAMPLE.stat())))
            with SAMPLE.open() as f:
                rows = csv.DictReader(f)
                next(rows)
                for r in rows:
                    conn.execute(
                        "INSERT INTO calls VALUES(NULL,?,?,?,?,?,?,?)",
                        (
                            "pkid:" + r["pkid"],
                            r["dateTimeOrigination"],
                            r["callingPartyNumber"],
                            r["originalCalledPartyNumber"],
                            r["finalCalledPartyNumber"],
                            r["dateTimeConnect"],
                            r["duration"],
                        ),
                    )
        initialize(db)
        self.assertEqual(import_file(db, SAMPLE), 0)
        with connection(db) as conn:
            self.assertEqual(conn.execute("SELECT count(source_fields) FROM calls").fetchone()[0], 10)


if __name__ == "__main__":
    unittest.main()
