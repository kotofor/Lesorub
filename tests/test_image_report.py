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
    def test_empty_alpine_fix_state_is_visible_and_still_compared(self):
        item = finding("A", "High", "", "busybox")
        item["vulnerability"]["fix"]["versions"] = []
        text, current, blocked = summarize({"matches": [item]}, set())
        self.assertIn("busybox 1:2.0+build1 (unknown)", text)
        self.assertIn("`A` **новое**", text)
        self.assertEqual(current, {"A"})
        self.assertEqual(blocked, set())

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

    def test_lower_severities_show_fixes_without_affecting_gate_or_comparison(self):
        fixed = finding("C", "Medium", "fixed", "lib-demo")
        fixed["vulnerability"]["fix"]["versions"] = ["1:2.1~rc1", "1:2.2+deb13u1"]
        fixed["artifact"]["locations"] = [{"path": "private-file"}]
        report = {
            "matches": [
                fixed,
                fixed,
                finding("C", "Medium", "not-fixed"),
                finding("D", "Low", "fixed"),
                finding("E", "Negligible", "wont-fix"),
                finding("F", "Unknown", "unknown"),
                finding("B", "High", "not-fixed"),
            ],
        }
        text, current, blocked = summarize(report, {"B"})
        self.assertEqual(current, {"B"})
        self.assertEqual(blocked, set())
        self.assertIn("Всего идентификаторов Grype — 5", text)
        self.assertIn("| Medium | 1 | 1 |", text)
        self.assertIn("| Low | 1 | 1 |", text)
        self.assertIn("| Negligible | 1 | 0 |", text)
        self.assertIn("| Unknown | 1 | 0 |", text)
        self.assertNotIn("**новое**", text)
        self.assertNotIn("private-file", text)
        self.assertEqual(text.count("`C`"), 1)
        self.assertEqual(text.count("lib-demo 1:2.0+build1 (fixed) → 1:2.1~rc1, 1:2.2+deb13u1"), 1)
        self.assertLess(text.index("`B`"), text.index("<details>"))
        self.assertLess(text.index("<details>"), text.index("`F`"))

    def test_limit_summary_only_and_preserve_complete_log(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        report, baseline, summary = root / "report", root / "ids", root / "summary"
        matches = [finding(f"M-{i:04}", "Medium", "fixed") for i in range(100)]
        matches.append(finding("H", "High", "not-fixed"))
        report.write_text(json.dumps({"matches": matches}))
        env = {"GITHUB_STEP_SUMMARY": str(summary), "LESORUB_VARIANT": "lite"}
        output = StringIO()
        with (
            patch.dict(os.environ, env),
            patch("tools.image_report.SUMMARY_BYTES", 1200),
            redirect_stdout(output),
        ):
            self.assertEqual(main(report, baseline), 0)
        text = summary.read_text()
        self.assertIn("## Grype · lite", text)
        self.assertIn("`H`", text)
        self.assertIn("</details>", text)
        self.assertIn("Сводка сокращена", text)
        self.assertNotIn("M-0099", text)
        self.assertIn("M-0099", output.getvalue())
        self.assertEqual(json.loads(baseline.read_text()), ["H"])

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

    def test_reject_malformed_or_unsafe_fix_versions_even_at_low_severity(self):
        for versions in ("1.2", ["1.2\n::error::"], ["1.2`|"]):
            item = finding("C", "Low", "fixed")
            item["vulnerability"]["fix"]["versions"] = versions
            with self.subTest(versions=versions), self.assertRaises((TypeError, ValueError)):
                summarize({"matches": [item]}, None)
