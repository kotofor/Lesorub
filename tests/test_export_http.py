import re
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from html import unescape
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from starlette.testclient import TestClient

from calllog.__main__ import build_app
from calllog.store import connection, initialize

SOURCE = "Офис + филиал & склад"
DAY = "2026-11-24"
FILTERS = {"number": "0123", "direction": "in", "since": DAY, "until": DAY, "collection": SOURCE}


class ExportHTTPTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(root) / "calls.db"
        initialize(db)
        zone = ZoneInfo("Europe/Moscow")
        start = int(datetime(2026, 11, 24, tzinfo=zone).timestamp())
        # 52 matches, including each incoming party field. Ties span the page boundary.
        calls = [
            (86399, "1000", "0123", "1100", "", SOURCE),
            (0, "1000", "1100", "0123", "", SOURCE),
            (0, "1000", "1100", "1200", "0123", SOURCE),
            *[(0, "1000", "0123", "0123", "", SOURCE)] * 49,
            (0, "1000", "0123", "0123", "", "Другой источник"),
            (-1, "1000", "0123", "0123", "", SOURCE),
            (86400, "1000", "0123", "0123", "", SOURCE),
            (1, "0123", "1100", "1100", "", SOURCE),
            (2, "1000", "1100", "1100", "", SOURCE),
        ]
        with connection(db) as conn, conn:
            conn.executemany(
                """INSERT INTO calls(id, record_key, started, caller, original, destination,
                                     redirect, collection, connected, duration)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)""",
                [(i, str(i), start + seconds, *fields) for i, (seconds, *fields) in enumerate(calls, 1)],
            )
        self.client = self.enterContext(
            TestClient(build_app(db, zone, re.compile("[0-9]{4}")), base_url="http://localhost")
        )

    def download(self, path="/export.xlsx", **params):
        response = self.client.get(path, params=params or None)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(
            response.headers["content-type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertRegex(response.headers["content-disposition"], r"^attachment;.*\.xlsx")
        with closing(load_workbook(BytesIO(response.content), read_only=True)) as book:
            self.assertEqual(book.sheetnames, ["Вызовы"])
            headers, *rows = book.active.values
            self.assertTrue(all(headers))
            self.assertIn("Начало", headers[0])
            self.assertIn("ID", headers[-1])
            return rows

    def test_second_page_link_exports_all_filtered_calls_in_journal_order(self):
        page = self.client.get("/", params=FILTERS | {"page": 2})
        self.assertIn("Найдено записей: 52<", page.text)
        link = re.search(r'href="(/export\.xlsx[^"]*)"', page.text)
        self.assertIsNotNone(link)
        self.assertNotIn("page=", link[1])
        rows = self.download(unescape(link[1]))
        self.assertEqual([row[-1] for row in rows], [1, *range(52, 1, -1)])
        self.assertEqual(rows[0][0], datetime(2026, 11, 24, 23, 59, 59))
        self.assertEqual(rows[-1][0], datetime(2026, 11, 24))
        self.assertEqual(rows, self.download(**FILTERS, page=1))
        self.assertEqual(rows, self.download(**FILTERS, page=2))

    def test_all_subscribers_and_outgoing_only(self):
        rows = self.download()
        self.assertEqual([row[-1] for row in rows], [55, 1, 57, 56, *range(53, 1, -1), 54])
        self.assertEqual(rows, self.download(number=" ", direction="in", page=2))
        outgoing = self.download(number="0123", direction="out")
        self.assertEqual([row[-1] for row in outgoing], [56])

    def test_no_matches_has_only_headers(self):
        self.assertEqual(self.download(number="0000"), [])

    def test_invalid_filters_do_not_download_all_calls(self):
        for bad in ({"number": "12"}, {"direction": "bad"}, {"until": "2026-02-30"}, {"since": "2026-11-25"}):
            with self.subTest(bad=bad):
                response = self.client.get("/export.xlsx", params=FILTERS | bad)
                self.assertEqual(response.status_code, 400)
                self.assertNotIn("content-disposition", response.headers)
