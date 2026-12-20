"""Summarize Grype JSON for CI and retain only identifiers for the next comparison."""

import json
import os
import re
import sys
from pathlib import Path


def identifier(value):
    # Package names and versions are image metadata. Keep Markdown and CI commands out.
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._+~:@/-]{1,200}", value):
        raise ValueError("Invalid Grype identifier")
    return value


def summarize(report, previous):
    matches = report["matches"]
    if not isinstance(matches, list):
        raise TypeError("Expected a Grype matches array")
    findings = {}
    all_ids = set()
    blocked = set()
    for match in matches:
        advisory = match["vulnerability"]
        code = identifier(advisory["id"])
        all_ids.add(code)
        severity = advisory["severity"].lower()
        if severity not in {"critical", "high"}:
            continue
        package = match["artifact"]
        name = identifier(package["name"])
        version = identifier(package["version"])
        state = identifier(advisory["fix"]["state"])
        if state == "fixed":
            blocked.add(code)
        findings.setdefault((severity, code), set()).add(f"{name} {version} ({state})")

    current = {code for _, code in findings}
    lines = [
        (
            f"Всего идентификаторов Grype — {len(all_ids)}. High и Critical — {len(current)}. "
            f"С доступным исправлением — {len(blocked)}."
        ),
        "",
    ]
    if previous is None:
        lines.append("Нет предыдущего отчёта для сравнения.")
    else:
        lines.append(f"Новых — {len(current - previous)}. Больше не отмечены — {len(previous - current)}.")
    if findings:
        lines.extend(["", "| Уровень | Идентификатор | Пакеты и статус исправления |", "|---|---|---|"])
        for (severity, code), packages in sorted(findings.items()):
            flag = " **новое**" if previous is not None and code not in previous else ""
            lines.append(f"| {severity.title()} | `{code}`{flag} | {', '.join(sorted(packages))} |")
    return "\n".join(lines), current, blocked


def main(report_path, baseline):
    previous = set(json.loads(baseline.read_text())) if baseline.is_file() else None
    text, current, blocked = summarize(json.loads(report_path.read_text()), previous)
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            print(f"## Grype · {identifier(os.environ['LESORUB_VARIANT'])}\n\n{text}", file=output)
    if blocked:
        print(f"::error::{len(blocked)} High/Critical advisories have available fixes.")
        return 1
    if current:
        print(f"::warning::Review {len(current)} High/Critical advisories without a known fix.")
    baseline.write_text(json.dumps(sorted(current)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
