"""Judging findings that the candidate pool missed.

Runs the tools on finished cases only, and never says which tool made a finding.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from benchmarks.cases import Case, read_tree
from benchmarks.evaluation.collect import run_commit
from benchmarks.labeling.candidates import Candidate, pool
from benchmarks.labeling.store import Answer, Store
from benchmarks.mining.rules import is_test_file


def judge_outside(
    cases: list[Case],
    store: Store,
    clones: Mapping[str, Path],
    ask: Callable[..., str],
) -> int:
    finished = [case for case in cases if case.id in store.done]
    found = 0
    for case in finished:
        git_dir = clones[case.repo]
        files = read_tree(git_dir, case.parent)
        [output] = run_commit(git_dir, [case], ["migrascope"])
        inside = {(c.file, c.line) for c in pool(case, files, git_dir)}
        places = {(p.file, p.line) for listed in output.predictions.values() for p in listed}
        outside = sorted(p for p in places - inside if not is_test_file(p[0]))
        found += len(outside)
        for file, line in outside:
            if (case.id, file, line) in store.answers:
                continue
            from benchmarks.labeling.__main__ import describe

            print(f"\n{describe(case)}\nOutside the pool: {file}:{line}")
            key = ask(case, Candidate(file, line, False), files, git_dir)
            if key in ("q", "b"):
                return 0
            answer = {"y": "yes", "u": "unsure"}.get(key, "no")
            store.save(Answer(case.id, file, line, answer, outside=True))
    print(f"{found} findings outside the pool in {len(finished)} finished cases, all judged.")
    return 0
