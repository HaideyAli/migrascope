"""Turning one repository's history into benchmark cases."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, replace
from itertools import islice
from pathlib import Path
from typing import Any

from benchmarks.mining.clone import Repo, ensure_clone
from benchmarks.mining.history import changed_files, commits_adding_migrations, read_files
from benchmarks.mining.rules import MAX_CODE_FILES, Candidate, candidates, is_code_file
from migrascope.migrations.django import parse_django


class MiningError(Exception):
    pass


@dataclass(slots=True)
class MinedRepo:
    repo: Repo
    cases: list[dict[str, Any]]
    excluded: list[dict[str, Any]]
    migrations_read: int

    def counts(self) -> dict[str, Any]:
        """Totals only, so this is safe to print for held-out repositories."""
        groups: dict[str, Any] = {}
        for group in ("main", "zero_code"):
            members = [c for c in self.cases if c["group"] == group]
            groups[group] = {
                "commits": len({c["commit"] for c in members}),
                "cases": len(members),
            }
        return {
            "migrations_read": self.migrations_read,
            **groups,
            "excluded": dict(sorted(Counter(e["reason"] for e in self.excluded).items())),
        }


def mine(repo: Repo, git_dir: Path) -> MinedRepo:
    commits = list(commits_adding_migrations(git_dir, repo.pin))
    contents = read_files(git_dir, ((c.sha, path) for c in commits for path in c.added_migrations))
    found = []
    for commit in commits:
        files = [
            (path, parse_django(source, path))
            for path, source in zip(
                commit.added_migrations,
                islice(contents, len(commit.added_migrations)),
                strict=True,
            )
        ]
        if group := candidates(files, has_parent=commit.parent is not None):
            found.append((commit, group))

    changes = changed_files(git_dir, (commit.sha for commit, _ in found))
    result = MinedRepo(repo, [], [], sum(len(c.added_migrations) for c in commits))
    seen: set[object] = set()
    for commit, group in found:
        code_files = sum(is_code_file(path) for path in changes[commit.sha])
        for candidate in group:
            candidate = _apply_history_rules(candidate, seen, code_files)
            record = {
                "repo": repo.name,
                "commit": commit.sha,
                "parent": commit.parent,
                "code_files": code_files,
                **asdict(candidate),
            }
            if candidate.reason is None:
                del record["reason"]
                record["group"] = "main" if code_files else "zero_code"
                result.cases.append(record)
            else:
                result.excluded.append(record)
    return result


def _apply_history_rules(candidate: Candidate, seen: set[object], code_files: int) -> Candidate:
    if candidate.reason is not None:
        return candidate
    key = (candidate.target, candidate.scope)
    if key in seen:
        return replace(candidate, reason="duplicate_change")
    seen.add(key)
    if code_files > MAX_CODE_FILES:
        return replace(candidate, reason="too_many_code_files")
    return candidate


def clone_and_mine(repo: Repo, clones: Path) -> MinedRepo:
    try:
        return mine(repo, ensure_clone(repo, clones))
    except Exception as error:
        if repo.role == "heldout":
            # A message or traceback could quote held-out code.
            raise MiningError(f"{repo.name}: {type(error).__name__}") from None
        raise
