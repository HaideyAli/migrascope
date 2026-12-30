"""Time full scans against scans that reuse saved results, on real consecutive commits.

Every timed run is a process of its own. The variants take turns, because a laptop slows down
as it warms up, and running one variant after the other would favor the first.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from benchmarks.cases import load_cases
from benchmarks.mining.clone import Repo, ensure_clone, load_repos
from benchmarks.speed.report import render

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "benchmarks" / "results"
# The last version before any of this work, as a reference.
FIRST_VERSION = "f67508d"
type Run = dict[str, Any]


def main() -> int:
    repos = {repo.short_name: repo for repo in load_repos(Path(__file__).with_name("repos.toml"))}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", nargs="*", help=f"any of {', '.join(repos)} (default: all)")
    parser.add_argument("--commits", type=int, default=20)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--checks", type=int, default=10, help="migration checks to time")
    parser.add_argument("--full", type=int, help="commits to scan in full (default: all)")
    parser.add_argument("--clones", type=Path, default=ROOT / ".repos")
    parser.add_argument("--no-first", action="store_true", help="leave out the first version")
    parser.add_argument("--report", action="store_true", help="only write the table again")
    options = parser.parse_args()
    if unknown := set(options.repo) - set(repos):
        parser.error(f"unknown repo {sorted(unknown)[0]}")
    if not options.report:
        for name in options.repo or repos:
            measure(repos[name], options)
    found = [
        json.loads(path.read_text(encoding="utf-8"))
        for name in repos
        if (path := RESULTS / f"speed-{name}.json").exists()
    ]
    text = render(found)
    (RESULTS / "speed.md").write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


def measure(repo: Repo, options: argparse.Namespace) -> None:
    git_dir = ensure_clone(repo, options.clones)
    listed = git(git_dir, "rev-list", "--first-parent", "-n", str(options.commits + 1), repo.pin)
    first, *commits = reversed(listed.split())
    # Spread over the rounds and over the history.
    count = min(options.full or len(commits), len(commits))
    in_full = [commits[position * len(commits) // count] for position in range(count)]
    size = run("size", git_dir, first)
    scans: list[Run] = []
    checked: list[Run] = []
    record: dict[str, Any] = {
        "repo": repo.name,
        "from": first,
        "to": repo.pin,
        "commits": len(commits),
        "files": size["files"],
        "lines": size["lines"],
        "analyzer": git(ROOT, "rev-parse", "HEAD").strip(),
        "machine": machine(),
        "scans": scans,
        "checks": checked,
    }
    with tempfile.TemporaryDirectory() as folder, first_version(options.no_first) as before:
        caches = Path(folder)

        def note(kind: str, commit: str, result: Run) -> None:
            stop_if_different(scans, kind, commit, result)
            scans.append({"kind": kind, "commit": commit, **result})
            print(f"{repo.short_name} {kind:6} {commit[:10]} {result['seconds']:.1f} s", flush=True)

        saved = caches / "0"
        note("cold", first, run("scan", git_dir, first, saved))
        for number in range(options.rounds):
            for position, commit in enumerate(commits):
                # Starts from what a scan of the commit before it left behind.
                working = caches / "working"
                shutil.copy(caches / str(position), working)
                note("reused", commit, run("scan", git_dir, commit, working))
                shutil.copy(working, caches / str(position + 1))
                if commit in in_full and in_full.index(commit) % options.rounds == number:
                    note("full", commit, run("scan", git_dir, commit))
            if number < 3:
                note("cold", first, run("scan", git_dir, first, caches / f"cold{number}"))
                if before is not None:
                    note("first", first, run("first", git_dir, first, source=before))
                    for workers in (2, 4):
                        result = run("parallel", git_dir, first, workers)
                        note(f"parallel-{workers}", first, result)
        compare_digests(scans, commits, in_full)
        for base, head in checks(repo, options.checks):
            warm = caches / "check"
            warm.unlink(missing_ok=True)
            run("scan", git_dir, base, warm)
            for _ in range(3):
                shutil.copy(warm, caches / "working")
                pair: dict[str, Any] = {
                    "commit": head,
                    "full": run("check", git_dir, head, base),
                    "reused": run("check", git_dir, head, base, caches / "working"),
                }
                if pair["full"]["digest"] != pair["reused"]["digest"]:
                    raise SystemExit(f"{head}: the two checks report different findings")
                checked.append(pair)
            print(f"{repo.short_name} check  {head[:10]}", flush=True)
    path = RESULTS / f"speed-{repo.short_name}.json"
    path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8", newline="\n")


def stop_if_different(scans: list[Run], kind: str, commit: str, result: Run) -> None:
    """Stop at the first scan that disagrees, not hours later."""
    for other in scans:
        same_commit = other["commit"] == commit and "digest" in other and "digest" in result
        if same_commit and other["digest"] != result["digest"]:
            pair = f"{other['kind']} {other['digest']}, {kind} {result['digest']}"
            raise SystemExit(f"{commit}: two scans found different things ({pair})")


def compare_digests(scans: list[Run], commits: list[str], in_full: list[str]) -> None:
    """A faster scan that finds anything else is a bug, not a result."""
    compared = ("first", "cold", "full", "reused")
    start = {scan["digest"] for scan in scans if scan["kind"] in ("first", "cold")}
    if len(start) > 1:
        raise SystemExit("the first version and this one found different things")
    for commit in commits:
        relevant = [scan for scan in scans if scan["commit"] == commit]
        relevant = [scan for scan in relevant if scan["kind"] in compared]
        if commit in in_full and "full" not in {scan["kind"] for scan in relevant}:
            raise SystemExit(f"{commit}: the full scan is missing")
        if len({scan["digest"] for scan in relevant}) != 1:
            raise SystemExit(f"{commit}: scans of this commit found different things")


def checks(repo: Repo, count: int) -> list[tuple[str, str]]:
    """Commits from the accuracy benchmark that add a destructive migration, evenly spread."""
    if repo.role != "dev":
        return []
    cases = [case for case in load_cases("dev") if case.repo == repo.name and case.group == "main"]
    pairs = list(dict.fromkeys((case.parent, case.commit) for case in cases))
    step = max(len(pairs) // max(count, 1), 1)
    return pairs[step - 1 :: step][:count]


def run(mode: str, git_dir: Path, *arguments: object, source: Path | None = None) -> Run:
    # Explicit, so that a run from another working copy cannot pick up the installed analyzer.
    paths = [str((source or ROOT) / "src"), str(ROOT)]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}
    script = Path(__file__).with_name("run.py")
    command = [sys.executable, str(script), mode, str(git_dir), *map(str, arguments)]
    started = time.perf_counter()
    done = subprocess.run(command, env=environment, capture_output=True, text=True, check=False)
    seconds = time.perf_counter() - started
    if done.returncode != 0:
        raise SystemExit(f"{mode} failed:\n{done.stderr[-2000:]}")
    result: Run = json.loads(done.stdout)
    # Working out the digest is not part of the scan.
    return result | {"seconds": seconds - result.pop("untimed", 0.0)}


@contextmanager
def first_version(skipped: bool) -> Iterator[Path | None]:
    if skipped:
        yield None
        return
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "first"
        git(ROOT, "worktree", "add", "--quiet", "--detach", str(path), FIRST_VERSION)
        try:
            yield path
        finally:
            git(ROOT, "worktree", "remove", "--force", str(path))


def git(folder: Path, *arguments: str) -> str:
    command = ["git", "-C", str(folder), *arguments]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout


def machine() -> str:
    import platform

    name = platform.processor()
    if sys.platform == "win32":
        import winreg

        path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            name = str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
    return f"{name}, {platform.system()} {platform.release()}, Python {platform.python_version()}"


if __name__ == "__main__":
    sys.exit(main())
