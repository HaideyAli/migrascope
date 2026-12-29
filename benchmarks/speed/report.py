"""The speed table, from the recorded runs."""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from typing import Any


def percentile(values: Sequence[float], share: float) -> float:
    """The smallest value that at least ``share`` of the values do not exceed."""
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * round(share * 100) // 100) - 1)]


def render(records: list[dict[str, Any]]) -> str:
    lines = [
        "# Speed",
        "",
        "Written by `python -m benchmarks.speed`. Every run is a separate process, and the time "
        "covers all of it: starting Python, reading the commit from Git, replaying the "
        "migrations, scanning, and loading and saving the cache. Variants take turns.",
        "",
        "## Whole-project scan",
        "",
        "Consecutive commits are replayed. **Reused** starts from the results the commit before "
        "left behind. **Full** starts from nothing. Both found exactly the same on every commit "
        "that was scanned in full. Every reused scan was repeated, and every full scan is of "
        "another commit. The numbers of runs are under Setup.",
        "",
        "| Project | Full: median | p95 | Reused: median | p95 | Lower median | Files scanned "
        "again (median) | Peak memory, full / reused |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for record in records:
        full, reused = _of(record, "full"), _of(record, "reused")
        saved = 1 - _ratio(reused, full)
        again = statistics.median(s["scanned"] for s in record["scans"] if s["kind"] == "reused")
        lines.append(
            f"| {record['repo']} | {statistics.median(full):.1f} s | {percentile(full, 0.95):.1f} s"
            f" | {statistics.median(reused):.1f} s | {percentile(reused, 0.95):.1f} s"
            f" | {saved:.0%} | {again:.0f} of {record['files']:,}"
            f" | {_memory(record, 'full')} / {_memory(record, 'reused')} MB |"
        )
    lines += [
        "",
        "## Before and after, and what the cache costs",
        "",
        "**First version** is the analyzer before this work, which found the same. **Building the "
        "cache** is a full scan that also saves its results. **Two and four "
        "processes** divide a full scan. That is not "
        "part of the analyzer: every process needs a project of its own in memory, and only a "
        "scan that starts from nothing gets faster.",
        "",
        "| Project | First version | Full scan now | Building the cache | Cache size "
        "| Two processes | Four processes |",
        "|---|---|---|---|---|---|---|",
    ]
    for record in records:
        cold = _of(record, "cold")
        size = max(s["cache_mb"] for s in record["scans"] if s["kind"] == "cold")
        lines.append(
            f"| {record['repo']} | {_median(record, 'first')}"
            f" | {statistics.median(_of(record, 'full')):.1f} s"
            f" | {statistics.median(cold):.1f} s | {size:.0f} MB"
            f" | {_median(record, 'parallel-2')} | {_median(record, 'parallel-4')} |"
        )
    checked = [record for record in records if record["checks"]]
    if checked:
        lines += [
            "",
            "## Checking a migration",
            "",
            "`migrascope diff` on commits that add a destructive migration. It only scans files "
            "that mention a changed name, so it is faster than a whole scan to begin with. "
            "**Reused** starts from a scan of the parent commit.",
            "",
            "| Project | Commits | Full: median | p95 | Reused: median | p95 | Lower median |",
            "|---|---|---|---|---|---|---|",
        ]
    for record in checked:
        full = [pair["full"]["seconds"] for pair in record["checks"]]
        reused = [pair["reused"]["seconds"] for pair in record["checks"]]
        count = len({pair["commit"] for pair in record["checks"]})
        lines.append(
            f"| {record['repo']} | {count} | {statistics.median(full):.1f} s"
            f" | {percentile(full, 0.95):.1f} s | {statistics.median(reused):.1f} s"
            f" | {percentile(reused, 0.95):.1f} s | {1 - _ratio(reused, full):.0%} |"
        )
    lines += ["", "## Setup", ""]
    for record in records:
        kinds = [scan["kind"] for scan in record["scans"]]
        lines.append(
            f"- {record['repo']}: {record['commits']} commits up to `{record['to'][:10]}`, "
            f"{record['files']:,} files and {record['lines']:,} lines without migrations. "
            f"{kinds.count('reused')} reused and {kinds.count('full')} full scans. "
            f"Analyzer `{record['analyzer'][:10]}`."
        )
    lines += [f"- {machine}" for machine in sorted({record["machine"] for record in records})]
    return "\n".join(lines) + "\n"


def _of(record: dict[str, Any], kind: str) -> list[float]:
    return [scan["seconds"] for scan in record["scans"] if scan["kind"] == kind]


def _median(record: dict[str, Any], kind: str) -> str:
    seconds = _of(record, kind)
    return f"{statistics.median(seconds):.1f} s" if seconds else "not run"


def _ratio(new: Sequence[float], old: Sequence[float]) -> float:
    return statistics.median(new) / statistics.median(old)


def _memory(record: dict[str, Any], kind: str) -> int:
    return max(int(scan["peak_mb"]) for scan in record["scans"] if scan["kind"] == kind)
