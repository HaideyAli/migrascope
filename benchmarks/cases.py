"""Benchmark cases, and what every tool under test produces for them."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from migrascope.core.git import read_commit

DATASETS = Path(__file__).parent / "datasets"


@dataclass(frozen=True, slots=True)
class Case:
    repo: str
    commit: str
    parent: str
    app: str
    operation: str
    model: str
    field: str | None
    new_name: str | None
    scope: str
    file: str
    line: int
    group: str
    # The model's name at the parent commit, if this commit also renames it.
    parent_model: str | None

    @property
    def id(self) -> str:
        parts = [self.repo.split("/")[1], self.commit[:10], self.operation, self.app, self.model]
        name = "-".join([*parts, *([self.field] if self.field else [])])
        # One commit can change the two halves of a split migration separately.
        return f"{name}-{self.scope}".lower()

    @property
    def model_before(self) -> str:
        return self.parent_model or self.model

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> Case:
        return cls(**{name: record[name] for name in cls.__slots__})


@dataclass(frozen=True, slots=True, order=True)
class Prediction:
    """One line a tool says is affected."""

    file: str
    line: int
    reason: str
    confidence: str | None = None


class Tool(Protocol):
    def __call__(self, case: Case, files: Mapping[str, bytes]) -> list[Prediction]: ...


def load_cases(role: str) -> list[Case]:
    cases = []
    for path in sorted((DATASETS / role).glob("*.cases.jsonl")):
        lines = path.read_text(encoding="utf-8").splitlines()
        cases += [Case.from_record(json.loads(line)) for line in lines]
    return cases


def is_analyzed(path: str) -> bool:
    """Files any tool may report on. Migrations never count as affected code."""
    parts = PurePosixPath(path)
    return parts.suffix in (".py", ".sql") and "migrations" not in parts.parts[:-1]


def read_tree(git_dir: Path, commit: str) -> dict[str, bytes]:
    return read_commit(git_dir, commit)
