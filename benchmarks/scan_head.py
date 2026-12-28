"""Scan a development repo at its pinned HEAD: counts, and a seeded sample to check by hand.

Case labels are assigned blind, so this never looks at a benchmark commit.
"""

from __future__ import annotations

import argparse
import random
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

from benchmarks.cases import read_tree
from benchmarks.mining.clone import ensure_clone, load_repos
from migrascope.scanners.scan import ProjectScan, is_application_code, scan_project
from migrascope.schema.registry import Registry

ROOT = Path(__file__).resolve().parents[1]


def scan_part(git_dir: Path, commit: str, part: int, parts: int) -> ProjectScan:
    files = read_tree(git_dir, commit)
    paths = sorted(filter(is_application_code, files))[part::parts]
    return scan_project(files, Registry(files).snapshot().database, paths)


def main() -> int:
    repos = {r.name.split("/")[1]: r for r in load_repos() if r.role == "dev"}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", choices=sorted(repos))
    parser.add_argument("--sample", type=int, default=0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--unresolved", action="store_true", help="list the most common reasons")
    parser.add_argument("--workers", type=int, default=4)
    options = parser.parse_args()
    repo = repos[options.repo]

    git_dir = ensure_clone(repo, ROOT / ".repos")
    files = read_tree(git_dir, repo.pin)
    started = time.perf_counter()
    scan = ProjectScan()
    with ProcessPoolExecutor(options.workers) as pool:
        for part in pool.map(
            partial(scan_part, git_dir, repo.pin, parts=options.workers), range(options.workers)
        ):
            scan.references += part.references
            scan.unresolved += part.unresolved
    scan.references.sort(key=lambda r: (r.location.file, r.location.line, repr(r)))
    elapsed = time.perf_counter() - started

    scanned = sum(map(is_application_code, files))
    found, missed = len(scan.references), len(scan.unresolved)
    print(
        f"{repo.name} at {repo.pin[:10]}: {scanned} files, "
        f"{elapsed:.0f} s with {options.workers} processes"
    )
    print(f"{found} references, {missed} unresolved ({missed / max(found + missed, 1):.1%})")
    counts = Counter((r.kind.value, r.confidence.value) for r in scan.references)
    for (kind, confidence), count in sorted(counts.items()):
        print(f"  {kind:6} {confidence:7} {count:7}")
    if options.unresolved:
        reasons = Counter(u.reason.split(":")[0] for u in scan.unresolved)
        for reason, count in reasons.most_common(15):
            print(f"  {count:6} {reason}")
    for item in random.Random(options.seed).sample(scan.references, min(options.sample, found)):
        where = item.location
        print(
            f"\n{where.file}:{where.line}  {item.model or item.table}.{item.field or item.column}"
        )
        print(f"  {item.access.value} {item.confidence.value}: {item.resolution}")
        lines = files[where.file].decode("utf-8", errors="replace").split("\n")
        for number in range(max(where.line - 5, 0), min(where.line + 1, len(lines))):
            mark = ">" if number == where.line - 1 else " "
            print(f"  {mark} {lines[number][:130]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
