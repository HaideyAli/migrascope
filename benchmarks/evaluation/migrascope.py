"""Migrascope as a benchmark tool, with its optional parts switched off one at a time."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from benchmarks.cases import Case, Prediction
from migrascope.analysis.engine import Report, check_added
from migrascope.config import Config, Status
from migrascope.core.features import ALL_FEATURES, Features
from migrascope.core.git import git
from migrascope.core.types import Operation

_OPERATIONS = {
    "RenameField": Operation.RENAME_COLUMN,
    "RemoveField": Operation.DROP_COLUMN,
    "RenameModel": Operation.RENAME_TABLE,
    "DeleteModel": Operation.DROP_TABLE,
}
VARIANTS = {
    "migrascope": ALL_FEATURES,
    "no-aliases": Features(aliases=False),
    "no-imports": Features(imports=False),
    "no-schema": Features(schema=False),
    "no-types": Features(types=False),
    "no-constants": Features(constants=False),
}


@dataclass(slots=True)
class Result:
    breaking: list[Prediction] = field(default_factory=list)
    # Possible uses on values of unknown type, which the report does not call breaking.
    review: list[Prediction] = field(default_factory=list)
    # Places in the scanned files that could not be read.
    unread: int = 0
    # False if the analysis never saw the change this case is about.
    found: bool = False


def added_migrations(git_dir: Path, case: Case) -> dict[str, bytes]:
    """The migrations the historical commit adds."""
    listed = git(
        git_dir, "diff", "--no-renames", "--name-only", "--diff-filter=A", "-z",
        case.parent, case.commit,
    )  # fmt: skip
    paths = [p.decode("utf-8", errors="replace") for p in listed.split(b"\0") if p]
    wanted = [p for p in paths if "/migrations/" in f"/{p}" and p.endswith((".py", ".sql"))]
    return {p: git(git_dir, "show", f"{case.commit}:{p}") for p in wanted}


def analyze(
    cases: Sequence[Case],
    files: Mapping[str, bytes],
    migrations: Mapping[str, bytes],
    features: Features = ALL_FEATURES,
) -> list[Result]:
    """One result per case. All cases must come from the same commit."""
    report = check_added(files, migrations, Config(call_depth=0), features)
    return [select(case, report) for case in cases]


def select(case: Case, report: Report) -> Result:
    result = Result(unread=len(report.unread_code))
    for change in report.changes:
        made = change.change
        same = (
            made.operation is _OPERATIONS[case.operation]
            and made.location.file == case.file
            and (made.model or "").lower() == case.model.lower()
            and made.field == case.field
        )
        if not same or (case.scope != "both" and made.scope.value != case.scope):
            continue
        result.found = True
        for finding in change.findings:
            # Findings about the migration itself are not lines of application code.
            if finding.reference is None:
                continue
            place = finding.location
            made_by = Prediction(place.file, place.line, finding.message, finding.confidence.value)
            if finding.status is Status.BREAKING:
                result.breaking.append(made_by)
            elif finding.status is Status.UNRESOLVED:
                result.review.append(made_by)
    result.breaking = _best(result.breaking)
    result.review = _best(result.review)
    return result


def _best(predictions: list[Prediction]) -> list[Prediction]:
    """One prediction per line, with its highest confidence."""
    order = ["high", "medium", "low"]
    best: dict[tuple[str, int], Prediction] = {}
    for item in predictions:
        known = best.get((item.file, item.line))
        if known is None or order.index(item.confidence or "low") < order.index(
            known.confidence or "low"
        ):
            best[item.file, item.line] = item
    return [best[place] for place in sorted(best)]
