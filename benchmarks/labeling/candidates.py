"""Which lines of a case the labeler judges. See "Which lines are labeled" in METHODOLOGY.md."""

from __future__ import annotations

import hashlib
import random
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from benchmarks.cases import Case, is_analyzed
from benchmarks.mining.rules import is_test_file
from migrascope.core.git import git

LIMIT = 100
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? ")


@dataclass(frozen=True, slots=True)
class Candidate:
    file: str
    line: int
    # Whether the historical commit changed this line.
    changed: bool
    # How many candidates this one stands for.
    weight: float = 1.0


def names(case: Case, files: Mapping[str, bytes]) -> list[str]:
    """The old name, and names Django derives from it."""
    model = case.model_before
    if case.field is None:
        return [model, model.lower(), f"{model.lower()}_set", f"{case.app}_{model.lower()}"]
    found = [case.field, f"{case.field}_id", f"get_{case.field}_display"]
    # related_name is written where the field is defined.
    define = re.compile(
        rf"^[ \t]+{re.escape(case.field)}\s*(?::[^=\n]+)?=.*?\n"
        r"(?=\S|[ \t]+\w+\s*[=:(]|[ \t]*\n)",
        re.MULTILINE | re.DOTALL,
    )
    start = re.compile(rf"^class {re.escape(model)}\b", re.MULTILINE | re.IGNORECASE)
    for path, content in files.items():
        if not path.endswith(".py") or case.field.encode() not in content:
            continue
        source = content.decode("utf-8", errors="replace")
        for opening in start.finditer(source):
            end = re.compile(r"^\S", re.MULTILINE).search(source, opening.end() + 1)
            body = source[opening.start() : end.start() if end else len(source)]
            for definition in define.finditer(body):
                related = re.search(r"related_name\s*=\s*['\"](\w+)['\"]", definition.group())
                if related is not None:
                    found.append(related[1])
    return list(dict.fromkeys(found))


def changed_lines(git_dir: Path, case: Case) -> set[tuple[str, int]]:
    """Lines of the parent commit that the historical commit changed or deleted."""
    options = ["--no-renames", "--unified=0", "--no-color", "--no-ext-diff", "--src-prefix=a/"]
    diff = git(git_dir, "-c", "core.quotePath=false", "diff", *options, case.parent, case.commit)
    found = set()
    path = None
    for line in diff.split(b"\n"):
        if line.startswith(b"--- "):
            name = line[4:].rstrip(b"\t").decode("utf-8", errors="replace")
            path = name[2:] if name.startswith("a/") else None
        elif path is not None and (hunk := _HUNK.match(line)):
            first, count = int(hunk[1]), int(hunk[2] or 1)
            found |= {(path, number) for number in range(first, first + count)}
    return {(path, number) for path, number in found if is_analyzed(path)}


def pool(case: Case, files: Mapping[str, bytes], git_dir: Path) -> list[Candidate]:
    """Every candidate line, before sampling."""
    wanted = b"|".join(re.escape(name.encode()) for name in names(case, files))
    # \w covers the double underscores of a lookup such as customer__email__iexact.
    pattern = re.compile(rb"(?<!\w)(?:\w+__)?(?:" + wanted + rb")(?:__\w+)?(?!\w)", re.IGNORECASE)
    changed = changed_lines(git_dir, case)
    places = set(changed)
    for path, content in files.items():
        if is_analyzed(path) and pattern.search(content):
            for number, line in enumerate(content.split(b"\n"), 1):
                if pattern.search(line):
                    places.add((path, number))
    found = []
    for path, number in sorted(places):
        lines = files.get(path, b"").split(b"\n")
        # A blank line cannot use anything.
        if number <= len(lines) and lines[number - 1].strip():
            found.append(Candidate(path, number, (path, number) in changed))
    return found


def sample(case: Case, candidates: list[Candidate], *, tests: bool = False) -> list[Candidate]:
    """The candidates to label, each weighted by how many it stands for."""
    group = [c for c in candidates if is_test_file(c.file) is tests]
    if len(group) <= LIMIT:
        return group
    seed = hashlib.sha256(f"migrascope-labels-v1:{case.id}:{tests}".encode()).hexdigest()
    rng = random.Random(seed)
    strata = [[c for c in group if c.changed], [c for c in group if not c.changed]]
    first = min(len(strata[0]), max(LIMIT // 2, LIMIT - len(strata[1])))
    chosen = []
    for stratum, size in zip(strata, (first, LIMIT - first), strict=True):
        weight = len(stratum) / size if size else 0.0
        chosen += [Candidate(c.file, c.line, c.changed, weight) for c in rng.sample(stratum, size)]
    return sorted(chosen, key=lambda c: (c.file, c.line))
