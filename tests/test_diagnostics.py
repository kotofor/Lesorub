import csv
import re
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from starlette.testclient import TestClient

from calllog.__main__ import SAMPLE, SAMPLE_CMR, build_app
from calllog.diagnostics import reports_for_call
from calllog.store import InvalidCDR, connection, import_file, initialize


class DiagnosticTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "calls.db"
        initialize(self.db)
        self.client = self.enterContext(
            TestClient(
                build_app(self.db, ZoneInfo("Europe/Moscow"), re.compile("[0-9]{4}")),
                base_url="http://localhost",
            )
        )

    def write(self, sample, *overrides):
        with sample.open(newline="") as stream:
            data = csv.DictReader(stream)
            next(data)
            base = list(data)[-1]
        path = self.root / sample.name
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=base.keys())
            writer.writeheader()
            writer.writerows(base | row for row in overrides)
        return path

    def test_multiple_reports_and_late_ambiguous_leg(self):
        self.assertEqual(import_file(self.db, SAMPLE), 10)
        self.assertEqual(import_file(self.db, SAMPLE_CMR), 9)
        self.assertEqual(import_file(self.db, SAMPLE_CMR), 0)
        hold = self.write(SAMPLE_CMR, {"pkid": "hold", "jitter": "12"})
        self.assertEqual(import_file(self.db, hold), 1)
        with connection(self.db) as conn:
            self.assertEqual([r["side"] for r in reports_for_call(conn, 10)], ["orig", "dest", "dest"])
        transfer = self.write(SAMPLE, {"pkid": "second", "origLegCallIdentifier": "40001"})
        self.assertEqual(import_file(self.db, transfer), 1)
        with connection(self.db) as conn:
            self.assertEqual([r["side"] for r in reports_for_call(conn, 10)], ["orig"])
            self.assertEqual(reports_for_call(conn, 11), [])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM cmrs WHERE reason='ambiguous'").fetchone()[0], 2
            )

    def test_no_cross_source_cluster_manager_leg_or_time_match(self):
        import_file(self.db, SAMPLE, collection="A")
        import_file(self.db, SAMPLE_CMR, collection="B")
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(call_id) FROM cmrs").fetchone()[0], 0)
        self.assertEqual(import_file(self.db, SAMPLE_CMR, collection="A"), 9)
        rows = [
            {"globalCallId_ClusterId": "other"},
            {"globalCallID_callManagerId": "2"},
            {"callIdentifier": "9911"},
            {"dateTimeStamp": "1795530000"},
            {"globalCallID_callId": "20001"},
        ]
        bad = self.write(SAMPLE_CMR, *[r | {"pkid": str(i)} for i, r in enumerate(rows)])
        self.assertEqual(import_file(self.db, bad, collection="A"), 5)
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(call_id) FROM cmrs").fetchone()[0], 9)
            self.assertEqual(conn.execute("SELECT count(*) FROM calls").fetchone()[0], 10)

    def test_existing_database_backfilled_once_without_reimport(self):
        import_file(self.db, SAMPLE)
        with connection(self.db) as conn, conn:
            conn.execute("DROP TABLE cmrs")
            conn.execute("DROP TABLE call_keys")
        initialize(self.db)
        import_file(self.db, SAMPLE_CMR)
        initialize(self.db)
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM call_keys").fetchone()[0], 10)
            self.assertEqual(conn.execute("SELECT count(call_id) FROM cmrs").fetchone()[0], 9)

    def test_conflict_rolls_back_and_replay_is_safe(self):
        import_file(self.db, SAMPLE_CMR)
        path = self.write(SAMPLE_CMR, {"pkid": "extra"}, {"latency": "123456"})
        with self.assertRaises(InvalidCDR):
            import_file(self.db, path)
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM cmrs").fetchone()[0], 9)
        path = self.write(SAMPLE_CMR, {"pkid": "extra"}, {})
        self.assertEqual(import_file(self.db, path), 1)
        self.assertEqual(import_file(self.db, path), 0)

    def test_partial_measurements_and_negative_loss_are_not_averaged(self):
        import_file(self.db, SAMPLE)
        path = self.write(
            SAMPLE_CMR,
            {
                "numberPacketsLost": "-1",
                "jitter": "0",
                "latency": "",
                "callIdentifier": "",
                "varVQMetrics": "<script>bad</script>",
            },
        )
        import_file(self.db, path)
        text = self.client.get("/calls/10").text
        self.assertIn("Отрицательный счётчик", text)
        self.assertIn("Принимающая сторона", text)
        self.assertIn("Джиттер</dt><dd>0 мс", text)
        self.assertIn("Задержка</dt><dd>—", text)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)

    def token(self):
        page = self.client.get("/import")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["cache-control"], "no-store")
        return re.search(r'name="token" value="([^"]+)"', page.text)[1]

    def test_upload_and_card_and_filtered_export(self):
        upload = [
            ("files", ("../calls.csv", SAMPLE_CMR.read_bytes())),
            ("files", ("cdr_sample", SAMPLE.read_bytes())),
            ("files", ("broken", b"bad")),
        ]
        form = {"token": self.token(), "collection": "Филиал & архив"}
        response = self.client.post("/import", data=form, files=upload)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Добавлено CMR: 9", response.text)
        self.assertIn("Добавлено вызовов: 10", response.text)
        self.assertIn("отсутствуют поля", response.text)
        self.assertIn("Филиал &amp; архив", response.text)
        self.assertFalse((self.root / "calls.csv").exists())
        self.assertIn("Новых записей нет", self.client.post("/import", data=form, files=upload[:2]).text)
        self.assertIn("Найдено записей: 10<", self.client.get("/").text)
        listing = self.client.get("/?cmr=1").text
        self.assertIn("Найдено записей: 7<", listing)
        self.assertIn('href="/calls/10?cmr=1"', listing)
        self.assertIn('href="/export.xlsx?cmr=1"', listing)
        page = self.client.get("/calls/10?cmr=1").text
        for expected in (
            "1,00 %",
            "0,00 %",
            "17 мс",
            "48 мс",
            "4 мс",
            "29 мс",
            "Записей CMR: 2",
            "Устройство",
            "calls.csv",
            "MLQKav=4.1200",
            'href="/?cmr=1#call-10"',
        ):
            self.assertIn(expected, page)
        self.assertNotIn("нет измерений", page)
        self.assertIn("нет измерений", self.client.get("/calls/3").text)
        with closing(
            load_workbook(BytesIO(self.client.get("/export.xlsx?cmr=1").content), read_only=True)
        ) as book:
            _, *rows = book.active.values
            self.assertEqual([r[-1] for r in rows], [10, 9, 8, 7, 6, 2, 1])

    def test_post_requires_local_form(self):
        files = {"files": ("cmr_example", SAMPLE_CMR.read_bytes())}
        self.assertEqual(self.client.post("/import", files=files).status_code, 403)
        response = self.client.post(
            "/import", files=files, data={"token": self.token()}, headers={"Sec-Fetch-Site": "cross-site"}
        )
        self.assertEqual(response.status_code, 403)
        with connection(self.db) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM cmrs").fetchone()[0], 0)
