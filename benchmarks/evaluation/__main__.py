"""Score every tool on the labeled development cases.

    uv run python -m benchmarks.evaluation
    uv run python -m benchmarks.evaluation --ablations

Writes benchmarks/results/dev.json and dev.md. Only finished cases are used. ``--run`` picks
another name for the files, to keep an earlier version's results.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from benchmarks.cases import Case, load_cases, read_tree
from benchmarks.evaluation.collect import WITH_REVIEW, collect, load, save
from benchmarks.evaluation.migrascope import VARIANTS
from benchmarks.evaluation.report import Judged, build, to_markdown
from benchmarks.labeling.candidates import pool, sample
from benchmarks.labeling.order import in_order
from benchmarks.labeling.store import GROUND_TRUTH, Store
from benchmarks.mining.clone import ensure_clone, load_repos
from benchmarks.mining.rules import is_test_file

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "benchmarks/results"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ablations", action="store_true", help="also switch parts off")
    parser.add_argument("--reuse", action="store_true", help="use the predictions of the last run")
    parser.add_argument("--run", default="dev", help="name of the result files")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--clones", type=Path, default=ROOT / ".repos")
    options = parser.parse_args()

    owner = owners([Store("dev", name) for name in GROUND_TRUTH])
    cases = [c for c in in_order(load_cases("dev")) if c.id in owner]
    if not cases:
        print("No labeled cases yet. Label some with: uv run python -m benchmarks.labeling")
        return 1
    clones = {r.name: ensure_clone(r, options.clones) for r in load_repos() if r.role == "dev"}
    variants = list(VARIANTS) if options.ablations else ["migrascope"]
    raw = RESULTS / "raw" / f"{options.run}.jsonl"
    if not options.reuse:
        save(list(collect(cases, clones, variants, options.workers)), raw)
    outputs = {output.case: output for output in load(raw)}

    judged, sampled = [], 0
    for case in cases:
        unsampled = left_out(case, clones[case.repo])
        sampled += any(not is_test_file(file) for file, _ in unsampled)
        output = outputs[case.id]
        judged.append(
            Judged(
                case,
                owner[case.id].labels(case.id),
                unsampled,
                output.predictions,
                output.unread,
                GROUND_TRUTH[owner[case.id].path.stem],
            )
        )
    tools = ["v0-keyword", "v1-regex", "migrascope", WITH_REVIEW]
    tools += [name for name in variants if name != "migrascope"]
    data = build(judged, sampled, tools)
    RESULTS.mkdir(parents=True, exist_ok=True)
    text = to_markdown(data, "Development results")
    (RESULTS / f"{options.run}.json").write_text(
        json.dumps(data, indent=2) + "\n", "utf-8", newline="\n"
    )
    (RESULTS / f"{options.run}.md").write_text(text, "utf-8", newline="\n")
    print(text)
    return 0


def owners(stores: list[Store]) -> dict[str, Store]:
    """The store that labeled each finished case. Two labelers for one case is an error."""
    found: dict[str, Store] = {}
    for store in stores:
        for case in store.done:
            if case in found:
                raise ValueError(f"{case} is labeled in {found[case].path} and {store.path}")
            found[case] = store
    return found


def left_out(case: Case, git_dir: Path) -> set[tuple[str, int]]:
    """Candidates that were not labeled because the case was sampled."""
    everything = pool(case, read_tree(git_dir, case.parent), git_dir)
    chosen = {
        (c.file, c.line) for tests in (False, True) for c in sample(case, everything, tests=tests)
    }
    return {(c.file, c.line) for c in everything} - chosen


if __name__ == "__main__":
    sys.exit(main())
