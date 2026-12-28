"""The inclusion and exclusion rules from METHODOLOGY.md."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from migrascope.core.types import Operation, ParsedMigration, SchemaChange, Scope
from migrascope.migrations.django import SOUTH

MAX_CODE_FILES = 15

DESTRUCTIVE = {
    Operation.RENAME_COLUMN: "RenameField",
    Operation.DROP_COLUMN: "RemoveField",
    Operation.RENAME_TABLE: "RenameModel",
    Operation.DROP_TABLE: "DeleteModel",
}
_TEST_DIRECTORIES = {"test", "tests", "testing"}
_TEST_FILE = re.compile(r"tests\.py|conftest\.py|test_.*\.py|.*_test\.py")


def is_test_file(path: str) -> bool:
    parts = PurePosixPath(path)
    return bool(_TEST_DIRECTORIES & set(parts.parts[:-1]) or _TEST_FILE.fullmatch(parts.name))


def is_code_file(path: str) -> bool:
    parts = PurePosixPath(path)
    return parts.suffix == ".py" and "migrations" not in parts.parts[:-1] and not is_test_file(path)


@dataclass(frozen=True, slots=True, kw_only=True)
class Candidate:
    app: str
    operation: str
    model: str | None
    field: str | None
    new_name: str | None
    scope: str | None
    file: str
    line: int
    reason: str | None = None

    @property
    def target(self) -> tuple[str | None, ...]:
        """What is changed, ignoring scope. Django model and field names ignore case."""
        names = (self.model, self.field, self.new_name)
        return (self.app, self.operation, *(n.lower() if n else None for n in names))


def candidates(
    files: Sequence[tuple[str, ParsedMigration]], *, has_parent: bool
) -> list[Candidate]:
    """Destructive changes in one commit, with per-commit exclusions applied.

    Duplicates and commit size need information from outside the commit, so the caller
    applies those two.
    """
    found: list[Candidate] = []
    live = [(path, parsed) for path, parsed in files if not parsed.squashed]
    names = _names_present_afterwards(live)
    for path, parsed in files:
        app = PurePosixPath(path).parent.parent.name
        file_reason = None
        if parsed.squashed:
            file_reason = "squashed_migration"
        elif is_test_file(path):
            file_reason = "test_app_migration"
        elif not has_parent:
            file_reason = "no_parent_commit"

        changes = [c for c in parsed.changes if _is_django_destructive(c)]
        for change in changes:
            reason = file_reason
            if reason is None and _identity(app, change.model, change.field) in names:
                reason = "added_in_same_commit"
            if reason is None and change.field and _identity(app, change.model, None) in names:
                reason = "added_in_same_commit"
            found.append(
                Candidate(
                    app=app,
                    operation=DESTRUCTIVE[change.operation],
                    model=change.model,
                    field=change.field,
                    new_name=change.new_field or change.new_model,
                    scope=change.scope,
                    file=path,
                    line=change.location.line,
                    reason=reason,
                )
            )
        unresolved = [u for u in parsed.unresolved if u.operation in DESTRUCTIVE.values()]
        found.extend(
            _excluded(
                path, app, u.operation or "", u.location.line, "unresolved_operation", file_reason
            )
            for u in unresolved
        )
        found.extend(
            _excluded(path, app, SOUTH, u.location.line, "south_migration", file_reason)
            for u in parsed.unresolved
            if u.operation == SOUTH
        )
        raw = [c for c in parsed.changes if c.model is None and c.operation in DESTRUCTIVE]
        if raw and not changes and not unresolved:
            line = raw[0].location.line
            found.append(_excluded(path, app, "RunSQL", line, "raw_sql_only", file_reason))
    return _merge_scopes(found)


def _is_django_destructive(change: SchemaChange) -> bool:
    if change.model is None or change.operation not in DESTRUCTIVE:
        return False
    # AlterModelTable shares an operation with RenameModel but leaves the model name alone.
    return change.operation is not Operation.RENAME_TABLE or change.new_model is not None


def _identity(app: str, model: str | None, field: str | None) -> tuple[str, str, str | None]:
    return (app, (model or "").lower(), field.lower() if field else None)


def _names_present_afterwards(
    files: Sequence[tuple[str, ParsedMigration]],
) -> set[tuple[str, str, str | None]]:
    """Models and fields that this commit creates, or renames something else to."""
    names = set()
    for path, parsed in files:
        app = PurePosixPath(path).parent.parent.name
        for ignored in parsed.ignored:
            if ignored.operation == "CreateModel":
                names.add(_identity(app, ignored.model, None))
            elif ignored.operation == "AddField":
                names.add(_identity(app, ignored.model, ignored.field))
        for change in parsed.changes:
            if change.operation in (Operation.ADD_REQUIRED_COLUMN, Operation.ADD_OPTIONAL_COLUMN):
                if change.model is not None:
                    names.add(_identity(app, change.model, change.field))
            elif change.new_field is not None:
                names.add(_identity(app, change.model, change.new_field))
            elif change.new_model is not None:
                names.add(_identity(app, change.new_model, None))
    return names


def _excluded(
    path: str, app: str, operation: str, line: int, reason: str, file_reason: str | None
) -> Candidate:
    return Candidate(
        app=app,
        operation=operation,
        model=None,
        field=None,
        new_name=None,
        scope=None,
        file=path,
        line=line,
        reason=file_reason or reason,
    )


def _merge_scopes(found: list[Candidate]) -> list[Candidate]:
    """Fold the state and database halves of one change into a single candidate."""
    merged: dict[object, Candidate] = {}
    for candidate in found:
        # Changes with no known target cannot be shown to be the same change.
        key = (
            (candidate.target, candidate.reason)
            if candidate.model
            else (candidate.file, candidate.line, candidate.operation)
        )
        previous = merged.get(key)
        if previous is None:
            merged[key] = candidate
        elif previous.scope != candidate.scope:
            merged[key] = replace(previous, scope=Scope.BOTH)
    return list(merged.values())
