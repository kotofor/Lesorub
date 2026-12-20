import tempfile
import unittest
from datetime import datetime, timedelta
from functools import partial
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from calllog.excel import write_workbook

ZONE = ZoneInfo("Europe/Moscow")
CALL = {
    "id": 100,
    "started": 1704067199,
    "caller": "0100",
    "original": "+12025550142",
    "destination": "0200",
    "redirect": "0300",
    "connected": 1704067201,
    "duration": 90061,
    "has_connect_field": True,
    "collection": "Тест",
}


class ExcelTest(unittest.TestCase):
    def book(self, rows, number="", direction="all"):
        output = self.enterContext(tempfile.SpooledTemporaryFile(max_size=1024))
        write_workbook(output, rows, ZONE, number, direction)
        self.assertEqual(output.tell(), 0)
        book = load_workbook(output)
        self.addCleanup(book.close)
        return book

    def test_typed_values_local_time_direction_and_status(self):
        rows = [
            CALL,
            dict(CALL, caller="0101", destination="0100", duration=0),
            dict(CALL, connected=0, duration=0),
            dict(CALL, connected=0, duration=0, has_connect_field=False),
            dict(CALL, connected=0, has_connect_field=False),
        ]
        book = self.book(iter(rows), "0100")
        self.assertEqual(book.properties.creator, "Lesorub")
        sheet = book.active
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual(sheet.auto_filter.ref, "A1:L6")
        self.assertIn("Europe/Moscow", sheet["A1"].value)
        self.assertIn("Europe/Moscow", sheet["J1"].value)
        self.assertEqual(sheet["H2"].number_format, "[h]:mm:ss")
        self.assertEqual(
            tuple(cell.value for cell in sheet[2]),
            (
                datetime(2024, 1, 1, 2, 59, 59),
                "Исходящий",
                "0100",
                "+12025550142",
                "0200",
                "0300",
                "С ответом",
                timedelta(hours=25, minutes=1, seconds=1),
                90061,
                datetime(2024, 1, 1, 3, 0, 1),
                "Тест",
                100,
            ),
        )
        self.assertEqual(sheet["B3"].value, "Входящий")
        self.assertEqual(sheet["H3"].value, timedelta(0))
        self.assertEqual(
            [cell.value for cell in sheet["G"][1:]],
            ["С ответом", "С ответом", "Без ответа", "Ответ неизвестен", "С ответом"],
        )
        self.assertIsNone(sheet["J4"].value)
        self.assertIsNone(sheet["J6"].value)

    def test_untrusted_fields_are_literal_text_and_valid_xml(self):
        row = dict(
            CALL,
            caller="=1+1",
            original="#N/A",
            destination="-1234",
            redirect="@test",
            collection="=A1\x07\ufffe",
        )
        sheet = self.book([row, CALL]).active
        for key, expected in {
            "B2": "=1+1",
            "C2": "#N/A",
            "D2": "-1234",
            "E2": "@test",
            "J2": "=A1��",
            "B3": "0100",
            "C3": "+12025550142",
        }.items():
            with self.subTest(key=key):
                self.assertEqual(sheet[key].value, expected)
                self.assertEqual(sheet[key].data_type, "s")
                self.assertEqual(sheet[key].number_format, "@")

    def test_empty_and_multi_sheet_results_preserve_cursor_order(self):
        with patch("calllog.excel.MAX_ROWS", 3):
            for count, expected in [(0, [1]), (4, [3, 3]), (5, [3, 3, 2])]:
                with self.subTest(count=count):
                    ids = list(reversed(range(1, count + 1)))
                    book = self.book(dict(CALL, id=i) for i in ids)
                    self.assertEqual(book.sheetnames, ["Вызовы", "Вызовы 2", "Вызовы 3"][: len(expected)])
                    self.assertEqual([s.auto_filter.ref for s in book], [f"A1:K{n}" for n in expected])
                    self.assertEqual([cell.value for s in book for cell in s["K"][1:]], ids)
                    for sheet in book:
                        self.assertEqual(sheet["K1"].value, "ID записи")
                        self.assertNotIn("Направление", next(sheet.values))

    def test_interrupted_cursor_discards_temporary_plaintext(self):
        def faulty_rows():
            yield CALL
            raise RuntimeError("Ошибка чтения")

        with tempfile.TemporaryDirectory() as tmp:
            create_temp = partial(tempfile.NamedTemporaryFile, dir=tmp)
            with (
                patch("openpyxl.worksheet._writer.NamedTemporaryFile", create_temp),
                self.assertRaisesRegex(RuntimeError, "Ошибка чтения"),
            ):
                write_workbook(BytesIO(), faulty_rows(), ZONE, "", "all")
            self.assertEqual(list(Path(tmp).iterdir()), [])
