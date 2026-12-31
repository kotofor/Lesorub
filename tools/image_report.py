"""Summarize Grype JSON for CI and retain only identifiers for the next comparison."""

import json
import os
import re
import sys
from pathlib import Path

PRIORITY = ("critical", "high")
OTHER = ("medium", "low", "negligible", "unknown")
LEVELS = PRIORITY + OTHER
SUMMARY_BYTES = 1_000_000  # Leave room for the heading and truncation notice within GitHub's 1 MiB.


def identifier(value):
    # Package names and versions are image metadata. Keep Markdown and CI commands out.
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._+~:@/-]{1,200}", value):
        raise ValueError("Invalid Grype identifier")
    return value


def affected_package(package, fix):
    name = identifier(package["name"])
    version = identifier(package["version"])
    # Alpine advisories sometimes carry an empty state without any fix versions.
    state = "unknown" if fix["state"] == "" else identifier(fix["state"])
    versions = fix.get("versions", [])
    if not isinstance(versions, list):
        raise TypeError("Expected a Grype fix versions array")
    targets = ", ".join(identifier(value) for value in versions)
    update = f" → {targets}" if targets else ""
    return f"`{name} {version} ({state}){update}`"


def summarize(report, previous):
    matches = report["matches"]
    if not isinstance(matches, list):
        raise TypeError("Expected a Grype matches array")
    findings = {level: {} for level in LEVELS}
    fixes = {level: set() for level in LEVELS}
    for match in matches:
        advisory = match["vulnerability"]
        code = identifier(advisory["id"])
        severity = advisory["severity"].lower()
        if severity not in findings:
            raise ValueError("Invalid Grype severity")
        fix = advisory["fix"]
        package = affected_package(match["artifact"], fix)
        findings[severity].setdefault(code, set()).add(package)
        if fix["state"] == "fixed":
            fixes[severity].add(code)

    all_ids = {code for group in findings.values() for code in group}
    current = {code for level in PRIORITY for code in findings[level]}
    blocked = {code for level in PRIORITY for code in fixes[level]}
    lines = [
        (
            f"Всего идентификаторов Grype — {len(all_ids)}. High и Critical — {len(current)}. "
            f"Из них с доступным исправлением — {len(blocked)}."
        ),
        "",
    ]
    if previous is None:
        lines.append("Нет предыдущего отчёта для сравнения.")
    else:
        lines.append(f"Новых — {len(current - previous)}. Больше не отмечены — {len(previous - current)}.")
    lines.extend(["", "| Уровень | Идентификаторов | С исправлением |", "|---|---:|---:|"])
    for level in LEVELS:
        lines.append(f"| {level.title()} | {len(findings[level])} | {len(fixes[level])} |")

    for levels in (PRIORITY, OTHER):
        if not any(findings[level] for level in levels):
            continue
        if levels == OTHER:
            lines.extend(["", "<details><summary>Остальные уровни</summary>"])
        lines.extend(
            ["", "| Уровень | Идентификатор | Пакет, версия, статус → исправлено в |", "|---|---|---|"]
        )
        for level in levels:
            for code, packages in sorted(findings[level].items()):
                is_new = levels == PRIORITY and previous is not None and code not in previous
                flag = " **новое**" if is_new else ""
                lines.append(f"| {level.title()} | `{code}`{flag} | {', '.join(sorted(packages))} |")
        if levels == OTHER:
            lines.extend(["", "</details>"])
    return "\n".join(lines), current, blocked


def job_summary(text):
    data = text.encode("utf-8")
    if len(data) <= SUMMARY_BYTES:
        return text
    # Truncate only the summary, at a whole row. The log still includes every finding.
    prefix = data[:SUMMARY_BYTES].rpartition(b"\n")[0].decode("utf-8")
    if "<details>" in prefix:
        prefix += "\n\n</details>"
    return prefix + "\n\nСводка сокращена. Полный список есть в журнале шага."


def main(report_path, baseline):
    previous = set(json.loads(baseline.read_text())) if baseline.is_file() else None
    text, current, blocked = summarize(json.loads(report_path.read_text()), previous)
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            print(
                f"## Grype · {identifier(os.environ['LESORUB_VARIANT'])}\n\n{job_summary(text)}", file=output
            )
    if blocked:
        print(f"::error::{len(blocked)} High/Critical advisories have available fixes.")
        return 1
    if current:
        print(f"::warning::Review {len(current)} High/Critical advisories without a known fix.")
    baseline.write_text(json.dumps(sorted(current)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
