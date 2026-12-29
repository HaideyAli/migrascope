"""SARIF, the format that GitHub code scanning and most editors read findings from."""

from __future__ import annotations

import json
from importlib.metadata import version
from typing import Any
from urllib.parse import quote

from migrascope.analysis.engine import Finding, Report
from migrascope.config import Severity, Status
from migrascope.reports.render import describe

_LEVELS = {
    Severity.CRITICAL: "error",
    Severity.HIGH: "error",
    Severity.MEDIUM: "warning",
    Severity.LOW: "note",
    Severity.INFO: "note",
}
_RULES = {
    Status.BREAKING: "Code uses something that a migration removes",
    Status.DEPLOY_ORDER_RISK: "The running version fails if the migration goes first",
    Status.UNRESOLVED: "Code may be affected by a migration, and a person has to check",
}


def to_sarif(report: Report) -> str:
    results = [
        _result(finding, describe(change.label, change.change))
        for change in report.changes
        for finding in change.findings
        if finding.status in _RULES and not finding.repeated
    ]
    driver = {
        "name": "Migrascope",
        "version": version("migrascope"),
        "informationUri": "https://github.com/HaideyAli/migrascope",
        "rules": [
            {"id": status.value, "shortDescription": {"text": text}}
            for status, text in _RULES.items()
        ],
    }
    run = {"tool": {"driver": driver}, "columnKind": "unicodeCodePoints", "results": results}
    schema = "https://json.schemastore.org/sarif-2.1.0.json"
    return json.dumps({"$schema": schema, "version": "2.1.0", "runs": [run]}, indent=2) + "\n"


def _result(finding: Finding, change: str) -> dict[str, Any]:
    place = finding.location
    return {
        "ruleId": finding.status.value,
        "level": _LEVELS[finding.severity],
        "message": {"text": f"{change}: {finding.message}"},
        "locations": [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": quote(place.file)},
                    "region": {"startLine": place.line},
                }
            }
        ],
        "properties": {
            "severity": finding.severity.value,
            "confidence": finding.confidence.value,
            "path": list(finding.path),
        },
    }
