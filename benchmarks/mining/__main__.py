"""Build the benchmark dataset, or check that it still matches the frozen one."""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from benchmarks.mining import manifest
from benchmarks.mining.clone import Repo, ensure_clone, load_repos
from benchmarks.mining.mine import MinedRepo, mine

ROOT = Path(__file__).resolve().parents[2]


class MiningError(Exception):
    pass


def _mine_one(repo: Repo, clones: Path) -> MinedRepo:
    try:
        return mine(repo, ensure_clone(repo, clones))
    except Exception as error:
        if repo.role == "heldout":
            # A message or traceback could quote held-out code.
            raise MiningError(f"{repo.name}: {type(error).__name__}") from None
        raise


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m benchmarks.mining", description=__doc__)
    parser.add_argument("--clones", type=Path, default=ROOT / ".repos")
    parser.add_argument("--output", type=Path, default=ROOT / "benchmarks" / "datasets")
    parser.add_argument("--role", choices=("dev", "heldout"), help="print counts, write nothing")
    parser.add_argument("--refreeze", action="store_true", help="replace a frozen dataset")
    options = parser.parse_args()

    repos = [r for r in load_repos() if options.role in (None, r.role)]
    with ProcessPoolExecutor(max_workers=3) as pool:
        mined = list(pool.map(_mine_one, repos, [options.clones] * len(repos)))
    for result in mined:
        _print_counts(result)
    if options.role is not None:
        return 0

    files = manifest.build(mined)
    print(f"\nmanifest sha256: {manifest.digest(files)}")
    changed = manifest.differing(files, options.output)
    if not changed:
        print("matches the frozen dataset")
        return 0
    if (options.output / "manifest.json").exists() and not options.refreeze:
        print(f"DIFFERS from the frozen dataset in {len(changed)} files", file=sys.stderr)
        return 1
    manifest.write(files, options.output)
    print(f"wrote {len(files)} files to {options.output}")
    return 0


def _print_counts(result: MinedRepo) -> None:
    counts = result.counts()
    print(f"\n{result.repo.name} ({result.repo.role}): {counts['migrations_read']} migrations read")
    for group in ("main", "zero_code"):
        print(f"  {group:10} {counts[group]['commits']:4} commits {counts[group]['cases']:5} cases")
    for reason, count in counts["excluded"].items():
        print(f"  excluded   {count:4} {reason}")


if __name__ == "__main__":
    sys.exit(main())
