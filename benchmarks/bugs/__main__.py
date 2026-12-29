"""The reported-bug study. See "Reported-bug study" in METHODOLOGY.md.

    uv run python -m benchmarks.bugs --confirm    check each bug yourself, before any result
    uv run python -m benchmarks.bugs              run the tool on the confirmed bugs, once

The first run is the published one, so it is never overwritten. ``--again`` checks the current
version and writes its result to a separate file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from benchmarks.mining.clone import Repo, ensure_clone
from migrascope.analysis.engine import compare
from migrascope.config import Config, Status
from migrascope.core.git import git, read_commit

ROOT = Path(__file__).resolve().parents[2]
LIST = ROOT / "benchmarks/datasets/reported_bugs.jsonl"
CONFIRMED = ROOT / "benchmarks/datasets/reported_bugs_confirmed.json"
RESULTS = ROOT / "benchmarks/results/reported_bugs.json"
CURRENT = ROOT / "benchmarks/results/reported_bugs_current.json"


@dataclass(frozen=True, slots=True)
class Bug:
    id: str
    repo: str
    # The commit that added the migration, and the one that later fixed the leftover code.
    cause: str
    fix: str
    migration: str
    operation: str
    old_name: str
    # File and line of each leftover use, in the cause commit.
    lines: tuple[tuple[str, int], ...]

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Bug:
        return cls(**{**record, "lines": tuple((file, line) for file, line in record["lines"])})


def load_bugs(path: Path = LIST) -> list[Bug]:
    return [Bug.from_record(json.loads(x)) for x in path.read_text("utf-8").splitlines()]


def digest(path: Path = LIST) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(bug: Bug, git_dir: Path) -> dict[str, Any]:
    base = read_commit(git_dir, f"{bug.cause}^")
    head = read_commit(git_dir, bug.cause)
    report = compare(base, head, Config(call_depth=0))
    found: dict[Status, set[tuple[str, int]]] = {status: set() for status in Status}
    for finding in report.findings:
        if finding.reference is not None:
            found[finding.status].add((finding.location.file, finding.location.line))
    lines = set(bug.lines)
    breaking = lines & found[Status.BREAKING]
    review = (lines & found[Status.UNRESOLVED]) - breaking
    return {
        "id": bug.id,
        "outcome": "caught" if breaking else "needs review" if review else "missed",
        "lines": len(lines),
        "breaking_lines": len(breaking),
        "review_lines": len(review),
        "verdict": report.verdict,
    }


def clone(bug: Bug, root: Path) -> Path:
    return ensure_clone(Repo(bug.repo, f"bugs/{bug.repo.split('/')[0]}", bug.fix), root)


def confirm(
    bugs: Sequence[Bug],
    answers: dict[str, str],
    save: Callable[[dict[str, str]], None],
    clones: Path,
    ask: Callable[[str], str] = input,
) -> None:
    for number, bug in enumerate(bugs, 1):
        if bug.id in answers:
            continue
        git_dir = clone(bug, clones)
        fix = git(git_dir, "log", "-1", "--format=%an, %as%n%n%B", bug.fix)
        print(f"\n{'=' * 78}\n[{number} of {len(bugs)}] {bug.id}")
        print(f"{bug.migration}: {bug.operation} {bug.old_name}")
        print(f"  added in https://github.com/{bug.repo}/commit/{bug.cause}")
        print(f"  fixed in https://github.com/{bug.repo}/commit/{bug.fix}\n")
        print("\n".join(fix.decode("utf-8", errors="replace").splitlines()[:16]))
        print("\nLeft behind in the commit that added the migration:")
        for file, line in bug.lines:
            source = git(git_dir, "show", f"{bug.cause}:{file}").decode("utf-8", errors="replace")
            print(f"  {file}:{line}  {source.splitlines()[line - 1].strip()[:110]}")
        while (key := ask("Is this a real leftover use of the old name? y/n/q > ").strip()) not in (
            "y",
            "n",
            "q",
        ):
            pass
        if key == "q":
            return
        answers[bug.id] = "yes" if key == "y" else "no"
        save(answers)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--again", action="store_true")
    parser.add_argument("--clones", type=Path, default=ROOT / ".repos")
    options = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    bugs = load_bugs()
    answers: dict[str, str] = {}
    if CONFIRMED.is_file():
        answers = json.loads(CONFIRMED.read_text("utf-8"))
    if options.confirm:
        confirm(bugs, answers, _save, options.clones)
        print(f"{len(answers)} of {len(bugs)} bugs checked.")
        return 0
    left = [bug for bug in bugs if bug.id not in answers]
    if left:
        print(f"{len(left)} of {len(bugs)} bugs still need: python -m benchmarks.bugs --confirm")
        return 1
    if options.again and not RESULTS.is_file():
        print("There is no first run yet.")
        return 1
    if RESULTS.is_file() and not options.again:
        print(f"Already run. The first result stands: {RESULTS.relative_to(ROOT).as_posix()}")
        return 1
    results = []
    for bug in bugs:
        if answers[bug.id] == "yes":
            results.append(check(bug, clone(bug, options.clones)))
            print(f"{bug.id}: {results[-1]['outcome']}", flush=True)
    caught = sum(result["outcome"] == "caught" for result in results)
    data = {"list_sha256": digest(), "bugs": len(results), "caught": caught, "results": results}
    output = CURRENT if options.again else RESULTS
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=2) + "\n", "utf-8", newline="\n")
    print(f"Caught {caught} of {len(results)}.")
    return 0


def _save(answers: dict[str, str]) -> None:
    CONFIRMED.write_text(json.dumps(answers, indent=2) + "\n", "utf-8", newline="\n")


def to_line(bug: Bug) -> str:
    return json.dumps(asdict(bug)) + "\n"


if __name__ == "__main__":
    sys.exit(main())
