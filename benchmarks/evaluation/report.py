"""Turns labels and predictions into the published tables."""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from benchmarks.cases import Case, Prediction
from benchmarks.evaluation.score import Label, Score, score

RESAMPLES = 2000


@dataclass(slots=True)
class Judged:
    """A labeled case with the tools' predictions for it."""

    case: Case
    labels: list[Label]
    # Candidates left out of the sample. The labeled ones already stand for them.
    unsampled: set[tuple[str, int]]
    predictions: Mapping[str, list[Prediction]]
    unread: int = 0
    labeled_by: str = "a person"

    def score(self, tool: str, *, tests: bool = False) -> Score:
        found = [p for p in self.predictions[tool] if (p.file, p.line) not in self.unsampled]
        return score(self.labels, found, tests=tests)


def total(scores: Sequence[Score]) -> Score:
    return sum(scores, Score())


def interval(
    groups: Sequence[Score], measure: Callable[[Score], float | None], seed: int = 0
) -> tuple[float, float] | None:
    """A 95% bootstrap interval, resampling whole commits.

    Cases from one commit tend to succeed or fail together, so treating each as independent
    would make the interval too narrow.
    """
    if len(groups) < 2:
        return None
    rng = random.Random(seed)
    values = []
    for _ in range(RESAMPLES):
        value = measure(total(rng.choices(groups, k=len(groups))))
        if value is not None:
            values.append(value)
    if not values:
        return None
    values.sort()
    return values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]


def summarize(judged: Sequence[Judged], tool: str, *, tests: bool = False) -> dict[str, Any]:
    by_commit: dict[str, list[Score]] = defaultdict(list)
    for item in judged:
        by_commit[item.case.commit].append(item.score(tool, tests=tests))
    commits = [total(scores) for scores in by_commit.values()]
    overall = total(commits)
    affected = [
        s for scores in by_commit.values() for s in scores if s.true_positives + s.false_negatives
    ]
    measures: dict[str, Callable[[Score], float | None]] = {
        "precision": lambda s: s.precision,
        "recall": lambda s: s.recall,
        "f1": lambda s: s.f1,
    }
    result: dict[str, Any] = {
        "cases": len(judged),
        "commits": len(commits),
        "true_positives": round(overall.true_positives, 1),
        "false_positives": round(overall.false_positives, 1),
        "false_negatives": round(overall.false_negatives, 1),
        "unjudged": len(overall.unjudged),
        "precision_floor": overall.precision_floor,
        "cases_with_affected_lines": len(affected),
        "migration_recall": (
            sum(s.true_positives > 0 for s in affected) / len(affected) if affected else None
        ),
    }
    for name, measure in measures.items():
        result[name] = measure(overall)
        result[f"{name}_interval"] = interval(commits, measure)
    return result


def by_confidence(judged: Sequence[Judged], tool: str) -> dict[str, dict[str, Any]]:
    """Precision at each confidence level. Recall has no meaning for one level alone."""
    result = {}
    for level in ("high", "medium", "low"):
        kept = [
            Judged(
                j.case,
                j.labels,
                j.unsampled,
                {tool: [p for p in j.predictions[tool] if p.confidence == level]},
            )
            for j in judged
        ]
        found = total([j.score(tool) for j in kept])
        result[level] = {
            "true_positives": round(found.true_positives, 1),
            "false_positives": round(found.false_positives, 1),
            "precision": found.precision,
        }
    return result


def build(judged: Sequence[Judged], sampled: int, tools: Sequence[str]) -> dict[str, Any]:
    groups: dict[str, dict[str, list[Judged]]] = {"repo": {}, "operation": {}}
    for item in judged:
        groups["repo"].setdefault(item.case.repo, []).append(item)
        groups["operation"].setdefault(item.case.operation, []).append(item)
    has_tests = any(j.score(tools[0], tests=True).true_positives for j in judged)
    return {
        "cases": len(judged),
        "commits": len({j.case.commit for j in judged}),
        "sampled_cases": sampled,
        "cases_labeled_by": dict(sorted(Counter(j.labeled_by for j in judged).items())),
        "labeled_lines": sum(len(j.labels) for j in judged),
        "unread_places": sum(j.unread for j in judged),
        "tools": {tool: summarize(judged, tool) for tool in tools},
        "tests": {tool: summarize(judged, tool, tests=True) for tool in tools} if has_tests else {},
        "confidence": by_confidence(judged, "migrascope"),
        "breakdown": {
            kind: {name: summarize(items, "migrascope") for name, items in sorted(found.items())}
            for kind, found in groups.items()
        },
    }


def to_markdown(data: Mapping[str, Any], title: str) -> str:
    who = " and ".join(f"{count} by {name}" for name, count in data["cases_labeled_by"].items())
    lines = [
        f"# {title}",
        "",
        f"{data['cases']} labeled cases from {data['commits']} commits, "
        f"{data['labeled_lines']} labeled lines. Cases labeled: {who}. "
        f"{data['sampled_cases']} cases had more than 100 "
        "candidates and were sampled. Ranges are 95% bootstrap intervals over commits. "
        "Rules: [METHODOLOGY.md](../METHODOLOGY.md).",
        "",
        "## Application code",
        "",
        *_table(data["tools"]),
    ]
    if data["tests"]:
        lines += ["", "## Test files", "", *_table(data["tests"])]
    lines += ["", "## Migrascope by confidence", "", "| Confidence | True | False | Precision |"]
    lines += ["|---|---|---|---|"]
    for level, row in data["confidence"].items():
        cells = (level, row["true_positives"], row["false_positives"], _percent(row["precision"]))
        lines.append("| {} | {} | {} | {} |".format(*cells))
    for kind, rows in data["breakdown"].items():
        lines += ["", f"## Migrascope by {kind}", "", *_table(rows, cases=True)]
    lines += [
        "",
        f"Migrascope could not read {data['unread_places']} places in the files it scanned.",
    ]
    return "\n".join(lines) + "\n"


def _table(rows: Mapping[str, Mapping[str, Any]], *, cases: bool = False) -> list[str]:
    lines = [
        "| | Precision | Recall | F1 | False positives | Migration recall "
        "| Unjudged | Precision if unjudged are wrong |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, row in rows.items():
        cells = [_range(row, m) for m in ("precision", "recall", "f1")]
        cells += [str(row["false_positives"]), _percent(row["migration_recall"])]
        cells += [str(row["unjudged"]), _percent(row["precision_floor"])]
        label = f"{name} ({row['cases']} cases)" if cases else name
        lines.append(f"| {label} | {' | '.join(cells)} |")
    return lines


def _range(row: Mapping[str, Any], measure: str) -> str:
    bounds = row[f"{measure}_interval"]
    shown = _percent(row[measure])
    return f"{shown} ({_percent(bounds[0])} to {_percent(bounds[1])})" if bounds else shown


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"
