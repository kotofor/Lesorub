import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tools.image_report import main, summarize


def finding(code, level, state, name="demo"):
    return {
        "vulnerability": {"id": code, "severity": level, "fix": {"state": state}},
        "artifact": {"name": name, "version": "1:2.0+build1"},
    }


class ImageReportTest(unittest.TestCase):
    def test_group_by_id_and_enforce_fix_on_any_affected_package(self):
        report = {
            "matches": [
                finding("A", "Critical", "not-fixed"),
                finding("A", "Critical", "fixed", "other"),
                finding("B", "High", "wont-fix"),
                finding("C", "Medium", "fixed"),
            ]
        }
        text, current, blocked = summarize(report, {"A", "D"})
        self.assertEqual(current, {"A", "B"})
        self.assertEqual(blocked, {"A"})
        self.assertIn("Новых — 1. Больше не отмечены — 1.", text)
        self.assertIn("`B` **новое**", text)
        self.assertIn("other 1:2.0+build1 (fixed)", text)
        self.assertEqual(text.count("`A`"), 1)

    def test_only_successful_checks_replace_baseline(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report, baseline = root / "report", root / "ids"
        output = StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(output):
            report.write_text(json.dumps({"matches": [finding("A", "High", "unknown")]}))
            self.assertEqual(main(report, baseline), 0)
            self.assertIn("::warning::", output.getvalue())
            report.write_text(json.dumps({"matches": [finding("B", "Critical", "fixed")]}))
            self.assertEqual(main(report, baseline), 1)
            self.assertIn("::error::", output.getvalue())
            self.assertEqual(json.loads(baseline.read_text()), ["A"])
            report.write_text('{"matches":[]}')
            self.assertEqual(main(report, baseline), 0)
            self.assertEqual(json.loads(baseline.read_text()), [])

    def test_reject_broken_report_and_untrusted_markdown(self):
        for report in ({}, {"matches": {}}, {"matches": [finding("A", "High", "fixed", "a\n::error::")]}):
            with self.subTest(report=report), self.assertRaises((KeyError, TypeError, ValueError)):
                summarize(report, None)
