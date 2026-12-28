"""Types shared by every parser and, later, by the analysis engine."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class Operation(StrEnum):
    RENAME_COLUMN = "rename_column"
    DROP_COLUMN = "drop_column"
    RENAME_TABLE = "rename_table"
    DROP_TABLE = "drop_table"
    CHANGE_TYPE = "change_type"
    SET_NOT_NULL = "set_not_null"
    # Required: an INSERT that omits the column fails.
    ADD_REQUIRED_COLUMN = "add_required_column"
    # Nullable, or filled in by the database.
    ADD_OPTIONAL_COLUMN = "add_optional_column"


class Scope(StrEnum):
    """What a change touches.

    Django tracks its own model state separately from the database, and
    SeparateDatabaseAndState can change one without the other.
    """

    STATE = "state"
    DATABASE = "database"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class Location:
    file: str
    line: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SchemaChange:
    operation: Operation
    location: Location
    scope: Scope
    schema: str | None = None
    table: str | None = None
    new_table: str | None = None
    column: str | None = None
    new_column: str | None = None
    old_type: str | None = None
    new_type: str | None = None
    model: str | None = None
    new_model: str | None = None
    field: str | None = None
    new_field: str | None = None
    # Attributes filled in by naming convention that earlier migrations could override.
    assumed: tuple[str, ...] = ()
    # Facts this file cannot establish. A non-empty value can mean the change is a no-op.
    unknown: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Unresolved:
    """Something that may change the schema but could not be interpreted."""

    location: Location
    reason: str
    operation: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Ignored:
    """An operation that was understood and is outside the tracked set."""

    location: Location
    operation: str
    model: str | None = None
    field: str | None = None


@dataclass(slots=True)
class ParsedMigration:
    path: str
    changes: list[SchemaChange] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)
    ignored: list[Ignored] = field(default_factory=list)
    squashed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
