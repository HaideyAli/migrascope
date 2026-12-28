"""Runs every tool on a set of cases and keeps the raw output.

Raw output shows what each tool found, so it is written to an ignored directory and is never
printed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from itertools import groupby
from pathlib import Path

from benchmarks.baselines import keyword, regex
from benchmarks.cases import Case, Prediction, read_tree
from benchmarks.evaluation.migrascope import VARIANTS, added_migrations, analyze

BASELINES = {"v0-keyword": keyword.predict, "v1-regex": regex.predict}
# Migrascope counting possible uses as well as certain ones.
WITH_REVIEW = "migrascope+review"


@dataclass(slots=True)
class Output:
    """What each tool predicts for one case."""

    case: str
    predictions: dict[str, list[Prediction]] = field(default_factory=dict)
    unread: int = 0
    # Whether Migrascope recognized the change at all.
    found: bool = False


def run_commit(git_dir: Path, cases: Sequence[Case], variants: Sequence[str]) -> list[Output]:
    """Cases from one commit share the same code, so it is read once."""
    files = read_tree(git_dir, cases[0].parent)
    migrations = added_migrations(git_dir, cases[0])
    outputs = [Output(case.id) for case in cases]
    for case, output in zip(cases, outputs, strict=True):
        for name, tool in BASELINES.items():
            output.predictions[name] = tool(case, files)
    for variant in variants:
        results = analyze(cases, files, migrations, VARIANTS[variant])
        for output, result in zip(outputs, results, strict=True):
            output.predictions[variant] = result.breaking
            if variant == "migrascope":
                both = {(p.file, p.line): p for p in (*result.review, *result.breaking)}
                output.predictions[WITH_REVIEW] = [both[place] for place in sorted(both)]
                output.unread, output.found = result.unread, result.found
    return outputs


def collect(
    cases: Sequence[Case], clones: Mapping[str, Path], variants: Sequence[str], workers: int
) -> Iterator[Output]:
    ordered = sorted(cases, key=lambda case: (case.repo, case.commit))
    groups = [list(group) for _, group in groupby(ordered, key=lambda c: (c.repo, c.commit))]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for outputs in pool.map(
            run_commit, [clones[g[0].repo] for g in groups], groups, [variants] * len(groups)
        ):
            yield from outputs


def save(outputs: Sequence[Output], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as file:
        for output in sorted(outputs, key=lambda o: o.case):
            file.write(json.dumps(asdict(output)) + "\n")


def load(path: Path) -> list[Output]:
    outputs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        record["predictions"] = {
            tool: [Prediction(**p) for p in found] for tool, found in record["predictions"].items()
        }
        outputs.append(Output(**record))
    return outputs
