"""Reading commits from a bare repository."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

# Explicit so that a user's Git configuration cannot change the dataset.
_RENAMES = ["-M50%", "-l5000"]


@dataclass(frozen=True, slots=True)
class NewMigration:
    path: str
    # Git reports a new migration as a rename when the commit also deletes a similar one.
    replaces: str | None = None


@dataclass(frozen=True, slots=True)
class Commit:
    sha: str
    parent: str | None
    migrations: tuple[NewMigration, ...]


def _git(git_dir: Path, *args: str) -> list[str]:
    return ["git", "--git-dir", str(git_dir), "-c", "core.quotepath=off", *args]


def commits_adding_migrations(git_dir: Path, pin: str) -> Iterator[Commit]:
    """Non-merge commits that add or rename a file under migrations/, oldest first."""
    output = subprocess.run(
        _git(
            git_dir,
            "log",
            "--no-merges",
            "--reverse",
            "--topo-order",
            "--no-show-signature",
            "--diff-filter=AR",
            "--name-status",
            "--format=%x00%H %P",
            *_RENAMES,
            pin,
            "--",
            "migrations/*.py",
            "*/migrations/*.py",
        ),
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", errors="replace")
    for record in output.split("\0")[1:]:
        header, _, rows = record.partition("\n")
        sha, *parents = header.split()
        found = []
        for row in rows.splitlines():
            _, *paths = row.split("\t")
            if paths and not paths[-1].endswith("/__init__.py"):
                found.append(NewMigration(paths[-1], paths[0] if len(paths) == 2 else None))
        if found:
            migrations = tuple(sorted(found, key=lambda m: m.path))
            yield Commit(sha, parents[0] if parents else None, migrations)


def changed_files(git_dir: Path, commits: Iterable[str]) -> dict[str, list[str]]:
    """Paths changed by each commit; a renamed file appears once, under its new path."""
    wanted = list(commits)
    output = subprocess.run(
        _git(git_dir, "diff-tree", "--stdin", "--root", "-r", "--name-status", *_RENAMES),
        input="".join(f"{sha}\n" for sha in wanted).encode(),
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", errors="replace")
    result: dict[str, list[str]] = {sha: [] for sha in wanted}
    current: list[str] = []
    for row in output.splitlines():
        if "\t" in row:
            current.append(row.split("\t")[-1])
        else:
            current = result[row.strip()]
    return result


def read_files(git_dir: Path, wanted: Iterable[tuple[str, str]]) -> Iterator[bytes]:
    """Contents of (commit, path) pairs, in order."""
    with subprocess.Popen(
        _git(git_dir, "cat-file", "--batch"), stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        for sha, path in wanted:
            process.stdin.write(f"{sha}:{path}\n".encode())
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise RuntimeError("git cat-file did not return a file")
            content = process.stdout.read(int(header[2]))
            process.stdout.read(1)
            yield content
        process.stdin.close()
