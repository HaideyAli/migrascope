"""Label benchmark cases in the terminal.

    uv run python -m benchmarks.labeling                         label the next case
    uv run python -m benchmarks.labeling --labeler friend --cases 10
    uv run python -m benchmarks.labeling --status
    uv run python -m benchmarks.labeling --agreement friend
    uv run python -m benchmarks.labeling --outside               judge findings outside the pool

Answers are saved as you give them, so you can stop at any time.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from benchmarks.cases import Case, load_cases, read_tree
from benchmarks.labeling.candidates import Candidate, pool, sample
from benchmarks.labeling.order import in_order
from benchmarks.labeling.store import Answer, Store, agreement
from benchmarks.mining.clone import ensure_clone, load_repos
from migrascope.core.git import git

ROOT = Path(__file__).resolve().parents[2]
_KEYS = {"y": "yes", "n": "no", "u": "unsure"}
_HELP = """\
  y  affected: this line fails or gives a wrong result once the migration has run
     (the line that defines a removed field or model counts, unless only Django loses it)
  n  not affected
  u  unsure
  r  "no" for the rest of this file
  m  show more lines        d  show what the real commit did to this file
  b  go back one            q  save and quit
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--labeler", default="main", help="whose answers these are")
    parser.add_argument("--cases", type=int, default=1, help="how many cases to go through")
    parser.add_argument(
        "--tests", action="store_true", help="label test files, not application code"
    )
    parser.add_argument("--role", choices=["dev", "heldout"], default="dev")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--agreement", metavar="LABELER")
    parser.add_argument("--outside", action="store_true")
    options = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    name = options.labeler + ("-tests" if options.tests else "")
    store = Store(options.role, name)
    cases = in_order(
        [c for c in load_cases(options.role) if c.group == "main"],
        by_repo=options.role == "heldout",
    )
    if options.status:
        print(f"{name}: {len(store.done)} of {len(cases)} cases, {len(store.answers)} lines")
        return 0
    if options.agreement:
        lines, share, kappa = agreement(store, Store(options.role, options.agreement))
        print(f"{lines} lines judged by both, {share:.1%} the same", end="")
        print(f", kappa {kappa:.2f}" if kappa is not None else "")
        return 0

    clones = {
        r.name: ensure_clone(r, ROOT / ".repos") for r in load_repos() if r.role == options.role
    }
    if options.outside:
        from benchmarks.labeling.outside import judge_outside

        return judge_outside(cases, store, clones, _ask_one)
    if options.labeler != "main":
        # The second person labels the same first cases, whatever the first has done since.
        cases = cases[: options.cases]
    left = [case for case in cases if case.id not in store.done]
    for case in left[: options.cases]:
        print("\nReading the project...")
        files = read_tree(clones[case.repo], case.parent)
        everything = pool(case, files, clones[case.repo])
        chosen = sample(case, everything, tests=options.tests)
        if not label_case(case, chosen, files, store, clones[case.repo]):
            print("Saved. Run the same command to continue.")
            return 0
        store.finish(case.id)
        print(f"Case done. {len(store.done)} finished.")
    return 0


def describe(case: Case) -> str:
    old = f"{case.model_before}.{case.field}" if case.field else case.model_before
    action = {
        "RenameField": f"renames the field {old} to {case.new_name}",
        "RemoveField": f"removes the field {old}",
        "RenameModel": f"renames the model {old} to {case.new_name}",
        "DeleteModel": f"deletes the model {old}",
    }[case.operation]
    where = {
        "both": "Both Django code and SQL lose the old name.",
        "state": "Only Django code loses the old name. The database keeps its table or column.",
        "database": "Only SQL loses the old name. Django's model stays the same.",
    }[case.scope]
    return (
        f"{case.repo}, commit {case.commit[:10]}\n{case.file}:{case.line} {action} "
        f'in the app "{case.app}".\n{where}'
    )


def label_case(
    case: Case,
    candidates: list[Candidate],
    files: Mapping[str, bytes],
    store: Store,
    git_dir: Path,
    ask: Callable[[str], str] = input,
) -> bool:
    """Go through one case. False if the labeler stopped early."""
    print("=" * 78 + f"\n{describe(case)}\n" + "=" * 78)
    print(
        "You are looking at the code from just before that commit. For each marked line: does it\n"
        "fail or give a wrong result once the migration has run, if nobody changes it?\n" + _HELP
    )
    position = 0
    while position < len(candidates) and _is_answered(store, case, candidates[position]):
        position += 1
    while position < len(candidates):
        candidate = candidates[position]
        print(f"\n[{position + 1} of {len(candidates)}] {candidate.file}:{candidate.line}")
        key = _ask_one(case, candidate, files, git_dir, ask)
        if key == "q":
            return False
        if key == "b":
            position = max(position - 1, 0)
            continue
        rest = [candidate]
        if key == "r":
            rest = [c for c in candidates[position:] if c.file == candidate.file]
        for item in rest:
            answer = _KEYS.get(key, "no")
            store.save(Answer(case.id, item.file, item.line, answer, item.weight))
        position += len(rest)
    return True


def _is_answered(store: Store, case: Case, candidate: Candidate) -> bool:
    return (case.id, candidate.file, candidate.line) in store.answers


def _ask_one(
    case: Case,
    candidate: Candidate,
    files: Mapping[str, bytes],
    git_dir: Path,
    ask: Callable[[str], str] = input,
) -> str:
    around = 5
    _show(files[candidate.file], candidate.line, around)
    while True:
        try:
            key = ask("y/n/u/r/m/d/b/q > ").strip().lower()[:1]
        except (EOFError, KeyboardInterrupt):
            return "q"
        if key == "m":
            around *= 3
            _show(files[candidate.file], candidate.line, around)
        elif key == "d":
            diff = git(
                git_dir, "diff", "--no-color", case.parent, case.commit, "--", candidate.file
            )
            print(diff.decode("utf-8", errors="replace") or "The commit did not touch this file.")
        elif key in ("y", "n", "u", "r", "b", "q"):
            return key
        else:
            print(_HELP)


def _show(content: bytes, line: int, around: int) -> None:
    lines = content.decode("utf-8", errors="replace").split("\n")
    for number in range(max(line - around, 1), min(line + around, len(lines)) + 1):
        mark = ">>" if number == line else "  "
        print(f"{mark} {number:5}  {lines[number - 1][:160]}")


if __name__ == "__main__":
    sys.exit(main())
