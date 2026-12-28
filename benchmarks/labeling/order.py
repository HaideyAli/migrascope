"""The fixed order in which cases are labeled."""

from __future__ import annotations

import hashlib
from collections import defaultdict

from benchmarks.cases import Case


def _hash(text: str) -> str:
    return hashlib.sha256(f"migrascope-v1:{text}".encode()).hexdigest()


def in_order(cases: list[Case], *, by_repo: bool = False) -> list[Case]:
    """One case per commit before any commit is used twice, both in hash order.

    ``by_repo`` takes the repositories in turn, as held-out labeling does.
    """
    if by_repo:
        groups = defaultdict(list)
        for case in cases:
            groups[case.repo].append(case)
        queues = [in_order(groups[repo]) for repo in sorted(groups)]
        longest = max(map(len, queues), default=0)
        return [q[i] for i in range(longest) for q in queues if i < len(q)]
    commits = defaultdict(list)
    for case in cases:
        commits[case.repo, case.commit].append(case)
    ranked = sorted(commits, key=lambda key: _hash(":".join(key)))
    for key in ranked:
        commits[key].sort(key=lambda case: _hash(f"{case.repo}:{case.commit}:{case.id}"))
    rounds = max(map(len, commits.values()), default=0)
    return [commits[key][i] for i in range(rounds) for key in ranked if i < len(commits[key])]
