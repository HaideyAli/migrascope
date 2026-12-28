"""Turns a report into text, Markdown, JSON or GitHub annotations."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict

from migrascope.analysis.engine import ChangeReport, Finding, Report
from migrascope.config import Severity, Status
from migrascope.core.types import Operation, SchemaChange, Unresolved

SCHEMA_VERSION = 1

_VERDICTS = {
    "breaking": "This migration breaks code that is still in use.",
    "deploy_order_risk": "The new code is ready, but the version running now is not.",
    "needs_review": "Nothing is certain to break, but some uses need a person to check.",
    "ok": "No affected code found.",
}
_ORDER = [Status.BREAKING, Status.DEPLOY_ORDER_RISK, Status.UNRESOLVED, Status.RESOLVED]
_HEADINGS = {
    Status.BREAKING: "Breaking",
    Status.DEPLOY_ORDER_RISK: "Deploy-order risk",
    Status.UNRESOLVED: "Needs review",
    Status.RESOLVED: "Resolved",
}
# Long lists hide what matters. JSON always has everything.
_SHOWN = {Status.UNRESOLVED: 5}
_SHOWN_BY_DEFAULT = 20
_SHOWN_UNREAD = 3
_MAX_ANNOTATIONS = 50


def describe(label: str, change: SchemaChange) -> str:
    column = change.new_column or change.new_field
    match change.operation:
        case Operation.RENAME_COLUMN:
            return f"Rename column {label} to {column}"
        case Operation.DROP_COLUMN:
            return f"Drop column {label}"
        case Operation.RENAME_TABLE:
            return f"Rename table {label} to {change.new_table or change.new_model}"
        case Operation.DROP_TABLE:
            return f"Drop table {label}"
        case Operation.CHANGE_TYPE:
            return (
                f"Change type of {label} from {change.old_type or '?'} to {change.new_type or '?'}"
            )
        case Operation.SET_NOT_NULL:
            return f"Make {label} NOT NULL"
        case _:
            return f"Add required column {label}"


def to_text(report: Report, sources: Mapping[str, bytes]) -> str:
    lines = [_VERDICTS[report.verdict], _summary(report)]
    for change in report.changes:
        where = change.change.location
        lines += ["", describe(change.label, change.change), f"  {where.file}:{where.line}"]
        for status, findings in _grouped(change):
            shown = _SHOWN.get(status, _SHOWN_BY_DEFAULT)
            if status is Status.RESOLVED:
                lines += ["", f"  Resolved: {_count(len(findings), 'use')} removed by the new code"]
                continue
            lines += ["", f"  {_HEADINGS[status]} ({len(findings)})"]
            for finding in findings[:shown]:
                rating = f"{finding.severity} severity, {finding.confidence} confidence"
                lines.append(f"    {_place(finding)}  [{rating}]")
                code = _code(sources, finding)
                if code and status is not Status.DEPLOY_ORDER_RISK:
                    lines.append(f"      > {code}")
                lines.append(f"      {finding.message}")
                lines.append(f"      path: {' -> '.join(finding.path)}")
                if finding.callers:
                    lines.append(f"      called by: {', '.join(finding.callers[:5])}")
            if len(findings) > shown:
                lines.append(f"    and {len(findings) - shown} more (use --format json for all)")
        if change.safe_path:
            lines += ["", "  A safer way"]
            lines += [f"    {n}. {step}" for n, step in enumerate(change.safe_path, 1)]
    lines += _unread_text(report)
    return "\n".join(map(_plain, lines)) + "\n"


def to_markdown(report: Report, sources: Mapping[str, bytes]) -> str:
    lines = ["## Migrascope", "", f"**{_VERDICTS[report.verdict]}** {_summary(report)}"]
    for change in report.changes:
        where = change.change.location
        lines += [
            "",
            f"### {_escape(describe(change.label, change.change))}",
            "",
            _code_cell(f"{where.file}:{where.line}"),
        ]
        for status, findings in _grouped(change):
            shown = _SHOWN.get(status, _SHOWN_BY_DEFAULT)
            if status is Status.RESOLVED:
                uses = _count(len(findings), "use")
                lines += ["", f"**Resolved:** {uses} removed by the new code."]
                continue
            lines += [
                "",
                f"**{_HEADINGS[status]}** ({len(findings)})",
                "",
                "| Location | Code | Why | Severity | Confidence |",
                "|---|---|---|---|---|",
            ]
            for finding in findings[:shown]:
                code = "" if status is Status.DEPLOY_ORDER_RISK else _code(sources, finding)
                cells = [
                    _code_cell(_place(finding)),
                    _code_cell(code),
                    _escape(finding.message),
                    finding.severity,
                    finding.confidence,
                ]
                lines.append("| " + " | ".join(cells) + " |")
            if len(findings) > shown:
                lines += ["", f"And {len(findings) - shown} more."]
        if change.safe_path:
            lines += ["", "<details><summary>A safer way to make this change</summary>", ""]
            lines += [f"{n}. {_escape(step)}" for n, step in enumerate(change.safe_path, 1)]
            lines += ["", "</details>"]
    if report.unread_migrations or report.unread_code or report.files_skipped:
        lines += ["", "<details><summary>What could not be checked</summary>", ""]
        lines += [f"- {_escape(line.strip())}" for line in _unread_text(report) if line.strip()]
        lines += ["", "</details>"]
    return "\n".join(lines) + "\n"


def to_json(report: Report) -> str:
    changes = []
    for change in report.changes:
        findings = []
        for finding in _sorted(change.findings):
            record = asdict(finding)
            # Repeating the change inside each of its findings would only add noise.
            del record["change"]
            findings.append(record)
        changes.append(
            {
                "summary": describe(change.label, change.change),
                "change": asdict(change.change),
                "findings": findings,
                "safe_path": change.safe_path,
            }
        )
    data = {
        "schema_version": SCHEMA_VERSION,
        "verdict": report.verdict,
        "counts": {status.value: report.count(status) for status in Status},
        "migrations": report.migrations,
        "changes": changes,
        "unread_migrations": [asdict(item) for item in report.unread_migrations],
        "unread_code": [asdict(item) for item in report.unread_code],
        "files_scanned": report.files_scanned,
        "files_skipped": report.files_skipped,
    }
    return json.dumps(data, indent=2) + "\n"


def to_annotations(report: Report) -> str:
    """Workflow commands that GitHub shows next to the lines of a pull request."""
    found = [f for f in report.findings if f.status is not Status.RESOLVED and not f.repeated]
    lines = []
    for finding in _sorted(found)[:_MAX_ANNOTATIONS]:
        severe = finding.status is Status.BREAKING and finding.severity is not Severity.LOW
        level = "error" if severe else "warning"
        if finding.status is Status.UNRESOLVED:
            level = "notice"
        place = finding.location
        title = f"Migrascope: {_HEADINGS[finding.status].lower()}"
        lines.append(
            f"::{level} file={_property(place.file)},line={place.line},title={_property(title)}"
            f"::{_data(finding.message)}"
        )
    return "".join(f"{line}\n" for line in lines)


def _summary(report: Report) -> str:
    counts = [
        f"{report.count(status)} {_HEADINGS[status].lower()}"
        for status in _ORDER
        if report.count(status)
    ]
    checked = (
        f"{_count(len(report.migrations), 'new migration')}, "
        f"{_count(len(report.changes), 'relevant change')}."
    )
    return f"{checked} {', '.join(counts).capitalize()}." if counts else checked


def _sorted(findings: list[Finding]) -> list[Finding]:
    severity, confidence = list(Severity), ["high", "medium", "low"]

    def rank(finding: Finding) -> tuple[int, bool, int, int, str, int]:
        return (
            _ORDER.index(finding.status),
            finding.in_tests,
            severity.index(finding.severity),
            confidence.index(finding.confidence),
            finding.location.file,
            finding.location.line,
        )

    return sorted(findings, key=rank)


def _grouped(change: ChangeReport) -> list[tuple[Status, list[Finding]]]:
    findings = _sorted([f for f in change.findings if not f.repeated])
    groups = [(status, [f for f in findings if f.status is status]) for status in _ORDER]
    return [(status, group) for status, group in groups if group]


def _unread_text(report: Report) -> list[str]:
    lines = []
    sections: list[tuple[str, list[Unresolved]]] = [
        ("Migration steps that could not be read", report.unread_migrations),
        ("Code that could not be read, and may hide a use", report.unread_code),
    ]
    for title, items in sections:
        if items:
            lines += ["", f"{title} ({len(items)})"]
            lines += [
                f"  {i.location.file}:{i.location.line}  {i.reason}" for i in items[:_SHOWN_UNREAD]
            ]
            if len(items) > _SHOWN_UNREAD:
                lines.append(f"  and {len(items) - _SHOWN_UNREAD} more (--format json lists all)")
    if report.files_skipped:
        lines += [
            "",
            f"Read {_count(report.files_scanned, 'file')}. {report.files_skipped} more never "
            "mention a changed name and were skipped, so a name built at run time there would be "
            "missed.",
        ]
    return lines


def _place(finding: Finding) -> str:
    return f"{_plain(finding.location.file)}:{finding.location.line}"


def _plain(text: str) -> str:
    """Names in the analyzed project may hold line breaks, which could forge output lines."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _code(sources: Mapping[str, bytes], finding: Finding) -> str:
    source = sources.get(finding.location.file)
    if source is None:
        return ""
    lines = source.decode("utf-8", errors="replace").split("\n")
    number = finding.location.line
    return lines[number - 1].strip()[:120] if number <= len(lines) else ""


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _escape(text: str) -> str:
    """Names come from the analyzed project, so they must not be able to add markup."""
    for char in "\\`*_[]<>|":
        text = text.replace(char, f"\\{char}")
    return " ".join(text.split())


def _code_cell(code: str) -> str:
    if not code:
        return ""
    # A code span ends at the first run of backticks as long as the one that opened it.
    code = _plain(code)
    fence = "`" * (max((len(run) for run in _runs(code)), default=0) + 1)
    return f"{fence} {code.replace('|', chr(92) + '|')} {fence}"


def _runs(code: str) -> list[str]:
    return [run for run in "".join(c if c == "`" else " " for c in code).split()]


def _data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _property(text: str) -> str:
    return _data(text).replace(":", "%3A").replace(",", "%2C")
