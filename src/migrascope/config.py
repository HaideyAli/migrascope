"""Settings read from ``migrascope.toml``."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from migrascope.core.types import Operation

FILE_NAME = "migrascope.toml"


class Status(StrEnum):
    # The new version of the code still uses something the migration takes away.
    BREAKING = "breaking"
    # Only the old version uses it.
    RESOLVED = "resolved"
    # The new version is fine, but the old one fails while both are running.
    DEPLOY_ORDER_RISK = "deploy_order_risk"
    # It uses the changed thing, and whether it breaks cannot be told from the code.
    UNRESOLVED = "unresolved"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


_REMOVES_A_NAME = {
    Status.BREAKING: Severity.CRITICAL,
    Status.DEPLOY_ORDER_RISK: Severity.HIGH,
    Status.UNRESOLVED: Severity.MEDIUM,
    Status.RESOLVED: Severity.INFO,
}
_TIGHTENS = {
    Status.BREAKING: Severity.HIGH,
    Status.DEPLOY_ORDER_RISK: Severity.HIGH,
    Status.UNRESOLVED: Severity.LOW,
    Status.RESOLVED: Severity.INFO,
}
# How bad each outcome is. Confidence, how sure the analyzer is, is reported separately.
SEVERITY: dict[Operation, dict[Status, Severity]] = {
    Operation.DROP_TABLE: _REMOVES_A_NAME,
    Operation.DROP_COLUMN: _REMOVES_A_NAME,
    Operation.RENAME_TABLE: _REMOVES_A_NAME,
    Operation.RENAME_COLUMN: _REMOVES_A_NAME,
    Operation.SET_NOT_NULL: _TIGHTENS,
    Operation.ADD_REQUIRED_COLUMN: _TIGHTENS,
    Operation.CHANGE_TYPE: {**_TIGHTENS, Status.UNRESOLVED: Severity.MEDIUM},
}

TEMPLATE = """\
# Files that should not be reported, as glob patterns.
ignore = []

# Exit with an error for "breaking" findings, for "risk" (breaking or deploy-order risk), for
# anything at least as severe as "critical", "high", "medium" or "low", or "never".
fail_on = "breaking"

# How many levels of callers to list for an affected function.
call_depth = 2

# How severe each outcome is: critical, high, medium, low or info. For example:
# [severity.rename_column]
# breaking = "critical"
# deploy_order_risk = "medium"
"""


FAIL_ON = ("breaking", "risk", "critical", "high", "medium", "low", "never")


class ConfigError(Exception):
    pass


@dataclass(slots=True)
class Config:
    ignore: tuple[str, ...] = ()
    fail_on: str = "breaking"
    call_depth: int = 2
    severity: dict[Operation, dict[Status, Severity]] = field(
        default_factory=lambda: {op: dict(rules) for op, rules in SEVERITY.items()}
    )

    def rate(self, operation: Operation, status: Status, *, in_tests: bool) -> Severity:
        # A broken test fails in CI, not in production.
        if in_tests and status is not Status.RESOLVED:
            return Severity.LOW
        return self.severity.get(operation, {}).get(status, Severity.INFO)

    def is_ignored(self, path: str) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in self.ignore)


def load_config(root: Path) -> Config:
    path = root / FILE_NAME
    if not path.is_file():
        return Config()
    try:
        return read_config(tomllib.loads(path.read_text(encoding="utf-8")))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{FILE_NAME}: {error}") from error


def read_config(data: Mapping[str, Any]) -> Config:
    config = Config()
    unknown = set(data) - {"ignore", "fail_on", "call_depth", "severity"}
    if unknown:
        raise ConfigError(f"{FILE_NAME}: unknown setting {sorted(unknown)[0]!r}")
    ignore = data.get("ignore", [])
    if not isinstance(ignore, list) or not all(isinstance(p, str) for p in ignore):
        raise ConfigError(f"{FILE_NAME}: ignore must be a list of patterns")
    config.ignore = tuple(ignore)
    config.fail_on = data.get("fail_on", config.fail_on)
    if config.fail_on not in FAIL_ON:
        raise ConfigError(f"{FILE_NAME}: fail_on must be one of {', '.join(FAIL_ON)}")
    config.call_depth = data.get("call_depth", config.call_depth)
    if type(config.call_depth) is not int or config.call_depth < 0:
        raise ConfigError(f"{FILE_NAME}: call_depth must be zero or more")
    rules = data.get("severity", {})
    if not isinstance(rules, dict) or not all(isinstance(r, dict) for r in rules.values()):
        raise ConfigError(f"{FILE_NAME}: severity must hold one table per operation")
    for operation, outcomes in rules.items():
        for status, severity in outcomes.items():
            try:
                config.severity.setdefault(Operation(operation), {})[Status(status)] = Severity(
                    severity
                )
            except ValueError as error:
                raise ConfigError(f"{FILE_NAME}: severity.{operation}: {error}") from error
    return config
