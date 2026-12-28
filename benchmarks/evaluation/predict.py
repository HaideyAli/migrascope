"""Run tools on the development cases and save what they report.

Prints totals only: labels are assigned before anyone sees a prediction.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from itertools import groupby
from pathlib import Path

from benchmarks.baselines import keyword, regex
from benchmarks.cases import Case, Prediction, Tool, load_cases, read_tree
from benchmarks.mining.clone import ensure_clone, load_repos

ROOT = Path(__file__).resolve().parents[2]
TOOLS: dict[str, Tool] = {"v0-keyword": keyword.predict, "v1-regex": regex.predict}

type Output = dict[str, list[tuple[Case, list[Prediction]]]]


def run_commit(git_dir: Path, cases: list[Case], tools: list[str]) -> Output:
    """Cases from one commit share a parent, so its files are read once."""
    files = read_tree(git_dir, cases[0].parent)
    return {name: [(case, TOOLS[name](case, files)) for case in cases] for name in tools}


def run(cases: list[Case], clones: Path, tools: list[str], workers: int) -> Iterator[Output]:
    repos = {repo.name: ensure_clone(repo, clones) for repo in load_repos() if repo.role == "dev"}
    ordered = sorted(cases, key=lambda case: (case.repo, case.commit))
    groups = [list(group) for _, group in groupby(ordered, key=lambda c: (c.repo, c.commit))]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        yield from pool.map(
            run_commit, [repos[g[0].repo] for g in groups], groups, [tools] * len(groups)
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clones", type=Path, default=ROOT / ".repos")
    parser.add_argument("--output", type=Path, default=ROOT / "benchmarks/results/raw")
    parser.add_argument("--tool", choices=sorted(TOOLS), action="append")
    parser.add_argument("--workers", type=int, default=4)
    options = parser.parse_args()
    tools = options.tool or list(TOOLS)

    options.output.mkdir(parents=True, exist_ok=True)
    totals: dict[str, int] = defaultdict(int)
    cases = load_cases("dev")
    outputs = {name: (options.output / f"{name}.jsonl").open("w", newline="\n") for name in tools}
    try:
        for result in run(cases, options.clones, tools, options.workers):
            for name, answers in result.items():
                for case, predictions in answers:
                    record = {"case": case.id, "predictions": [asdict(p) for p in predictions]}
                    outputs[name].write(json.dumps(record) + "\n")
                    totals[name] += len(predictions)
    finally:
        for file in outputs.values():
            file.close()
    for name in tools:
        print(f"{name:12} {len(cases)} cases {totals[name]:7} predictions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
