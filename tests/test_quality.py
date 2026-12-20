import csv
import re
import tempfile
import unittest
from contextlib import closing
from html import unescape
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from starlette.testclient import TestClient

from calllog.__main__ import SAMPLE, SAMPLE_CMR, build_app
from calllog.store import DEFAULT_COLLECTION, import_file, initialize


class QualityTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "calls.db"
        initialize(self.db)
        import_file(self.db, SAMPLE)
        app = build_app(self.db, ZoneInfo("Europe/Moscow"), re.compile("[0-9]{4}"))
        self.client = self.enterContext(TestClient(app, base_url="http://localhost"))

    def measurements(self, *rows):
        # Demo CDRs use global IDs 10001…10010, with two successive leg IDs per call.
        path = self.root / "cmr_test"
        with path.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                [
                    "cdrRecordType",
                    "globalCallID_callManagerId",
                    "globalCallID_callId",
                    "callIdentifier",
                    "numberPacketsLost",
                    "numberPacketsReceived",
                    "jitter",
                    "latency",
                ]
            )
            for call, leg, lost, received, jitter, latency in rows:
                writer.writerow([2, 1, 10000 + call, leg, lost, received, jitter, latency])
        self.assertEqual(import_file(self.db, path), len(rows))

    def page(self, ids, **filters):
        response = self.client.get("/", params=filters)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"Найдено записей: {len(ids)}<", response.text)
        self.assertEqual(re.findall(r'<tr id="call-(\d+)">', response.text), list(map(str, ids)))
        return response.text

    def link(self, html, pattern):
        match = re.search(pattern, html)
        self.assertIsNotNone(match)
        return unescape(match[1])

    def exported(self, html):
        url = self.link(html, r'href="(/export\.xlsx[^"]*)"')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        with closing(load_workbook(BytesIO(response.content), read_only=True)) as book:
            header, *rows = book.active.values
            self.assertEqual(
                header[-5:],
                (
                    "Качество связи",
                    "Потери, макс.",
                    "Джиттер, макс. (мс)",
                    "Задержка, макс. (мс)",
                    "ID записи",
                ),
            )
            return [row[-5:] for row in rows]

    def test_demo_statuses_and_search_in_journal_and_export(self):
        import_file(self.db, SAMPLE_CMR)
        for key, label, ids in (
            ("poor", "Плохое", [10, 8]),
            ("warn", "Снижено", [9]),
            ("good", "Хорошее", [7, 6, 2, 1]),
            ("unknown", "Нет оценки", [5, 4, 3]),
        ):
            with self.subTest(key=key):
                html = self.page(ids, quality=key)
                self.assertEqual(html.split("<tbody>")[1].count(f'grade-{key}">{label}</span>'), len(ids))
                self.assertEqual([(r[0], r[-1]) for r in self.exported(html)], [(label, i) for i in ids])
        self.page([10], loss="1,00")
        self.page([], loss="1.0001")
        self.page([8], jitter="37")
        self.page([9, 8], latency="105")
        self.page([], quality="warn", jitter="30")

    def test_each_warning_and_poor_boundary_inclusive(self):
        self.measurements(
            (1, 20001, 1, 199, 5, 15),
            (2, 20003, 1, 99, 5, 15),
            (3, 20005, 0, 100, 20, 15),
            (4, 20007, 0, 100, 30, 15),
            (5, 20009, 0, 100, 5, 100),
            (6, 20011, 0, 100, 5, 150),
            (7, 20013, 1, 200, 19, 99),
        )
        self.page([6, 4, 2], quality="poor")
        self.page([5, 3, 1], quality="warn")
        # 1/201 rounds to 0.50% for display, but stays below the actual threshold.
        self.page([7], quality="good")
        self.page([2, 1], loss="0,5")

    def test_independent_maxima_across_legs_match_once(self):
        self.measurements(
            (10, 20019, 2, 98, 1, 2),
            (10, 20020, 0, 200, 30, 150),
            (9, 20017, 0, 200, 30, 150),
            (8, 20015, 2, 98, 1, 2),
        )
        html = self.page([10], quality="poor", loss="2,0", jitter="30", latency="150")
        self.assertIn("Потери 2,00 % · Джиттер 30 мс · Задержка 150 мс", html)
        self.assertEqual(self.exported(html), [("Плохое", 0.02, 30, 150, 10)])
        card = self.client.get(self.link(html, r'href="(/calls/10[^"]*)"'))
        self.assertEqual(card.status_code, 200)
        self.assertEqual(card.text.count("reading-poor"), 3)
        self.assertEqual(card.text.count("reading-good"), 3)

    def test_unknown_measurements_are_distinct_from_zero(self):
        self.measurements(
            (1, 20001, 0, 0, 0, 0),
            (2, 20003, -1, 50, None, 10),
            (3, 20005, None, None, 30, None),
            (4, 20007, 0, 200, 0, 5),
            (5, 20009, 0, 200, 0, 0),
            (6, 20011, None, None, None, None),
        )
        self.page([3], quality="poor")
        self.page([4], quality="good")
        self.page([5, 4], loss="0")
        self.page([5, 4, 3, 1], jitter="0")
        self.page([5, 4, 2, 1], latency="0")
        html = self.page([6, 5, 2, 1], quality="unknown", cmr="1")
        self.assertEqual(
            self.exported(html),
            [
                ("Нет оценки", None, None, None, 6),
                ("Нет оценки", 0, 0, 0, 5),
                ("Нет оценки", None, None, 10, 2),
                ("Нет оценки", None, 0, 0, 1),
            ],
        )

    def test_invalid_queries_cannot_export_unfiltered_calls(self):
        for query in (
            "quality=invalid",
            "loss=100.01",
            "loss=-1",
            "jitter=NaN",
            "latency=inf",
            "jitter=1e2",
            "loss=0,12345",
            "loss=1&loss=0",
        ):
            for path in ("/", "/export.xlsx"):
                with self.subTest(query=query, path=path):
                    response = self.client.get(f"{path}?{query}")
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn("content-disposition", response.headers)

    @patch("calllog.store.PAGE_SIZE", 1)
    @patch("calllog.web.PAGE_SIZE", 1)
    def test_page_and_card_links_preserve_all_filters_and_export_spans_pages(self):
        import_file(self.db, SAMPLE_CMR)
        filters = {
            "number": "1001",
            "direction": "out",
            "since": "2026-11-24",
            "until": "2026-11-24",
            "collection": DEFAULT_COLLECTION,
            "cmr": "1",
            "quality": "good",
            "loss": "0,0",
            "jitter": "6",
            "latency": "25",
            "overview": "1",
        }
        first = self.client.get("/", params=filters)
        self.assertIn("Найдено записей: 2<", first.text)
        next_page = self.link(first.text, r'href="([^"]*)" rel="next"')
        self.assertEqual(dict(parse_qsl(urlsplit(next_page).query)), filters | {"page": "2"})
        second = self.client.get(next_page)
        self.assertEqual(second.status_code, 200)
        card = self.client.get(self.link(second.text, r'href="(/calls/1\?[^"]*)"'))
        self.assertEqual(card.status_code, 200)
        self.assertEqual(self.link(card.text, r'href="([^"]*#call-1)"'), next_page + "#call-1")
        self.assertEqual([r[-1] for r in self.exported(second.text)], [6, 1])
