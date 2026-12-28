"""What a set of new migrations takes away, in terms of the names the code used before them."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from migrascope.core.types import (
    ANY_TABLE,
    Operation,
    ParsedMigration,
    Reference,
    SchemaChange,
    Scope,
)
from migrascope.schema.state import Database, ProjectState

REMOVES_A_NAME = {
    Operation.DROP_TABLE,
    Operation.DROP_COLUMN,
    Operation.RENAME_TABLE,
    Operation.RENAME_COLUMN,
}


@dataclass(slots=True)
class Target:
    """One schema change, traced back to the names in use before any of the new migrations.

    A pull request can rename a column twice, or rename a table and then drop its column. The
    old code only knows the first names, and half-updated code may use any of them.
    """

    change: SchemaChange
    app: str | None
    # Every name the table and model have had, original first.
    tables: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    column: str | None = None
    field: str | None = None
    # Whether SQL, and Django code, can no longer use the old name once all migrations ran.
    gone_from_database: bool = False
    gone_from_state: bool = False

    @property
    def removes_a_name(self) -> bool:
        return self.change.operation in REMOVES_A_NAME

    @property
    def model_keys(self) -> list[tuple[str, str]]:
        return [(self.app, name.lower()) for name in self.models] if self.app else []

    @property
    def label(self) -> str:
        """The changed thing, by its original name."""
        base = self.tables[0] if self.tables else (self.models[0] if self.models else ANY_TABLE)
        return f"{base}.{self.column or self.field}" if self.is_column else base

    @property
    def is_column(self) -> bool:
        return self.change.operation not in (Operation.DROP_TABLE, Operation.RENAME_TABLE)

    def is_used_by(self, reference: Reference) -> bool:
        """Whether ``reference`` names what this change takes away or alters."""
        in_database = self.gone_from_database or not self.removes_a_name
        in_state = self.gone_from_state or not self.removes_a_name
        if not self.is_column:
            return (in_database and reference.table in self.tables) or (
                in_state and self._same_model(reference)
            )
        same_column = self.column is not None and reference.column == self.column
        if in_database and same_column and reference.table in self.tables:
            return True
        if in_state and self.field is not None and reference.field == self.field:
            return reference.table == ANY_TABLE or self._same_model(reference)
        return False

    def _same_model(self, reference: Reference) -> bool:
        app, _, name = (reference.model or "").partition(".")
        return (app, name.lower()) in self.model_keys


class _Names:
    """Follows names through renames, back to what they were called at the start."""

    def __init__(self) -> None:
        self.history: dict[tuple[Any, str], list[str]] = {}

    def of(self, scope: Any, name: str) -> list[str]:
        return self.history.get((scope, name), [name])

    def rename(self, scope: Any, old: str, new: str) -> None:
        names = self.of(scope, old)
        self.history.pop((scope, old), None)
        self.history[scope, new] = [*names, new]


def trace(
    before: ProjectState, migrations: list[tuple[ParsedMigration, str | None]], after: ProjectState
) -> list[Target]:
    """Every change that can affect code written for ``before``.

    Changes to tables and columns that these same migrations create are left out: no existing
    code can be using them.
    """
    tables, columns, models, fields = _Names(), _Names(), _Names(), _Names()
    created: set[tuple[str, str]] = set()
    created_models: set[tuple[str | None, str]] = set()
    targets = []
    for migration, app in migrations:
        for item in migration.ignored:
            if item.operation == "CreateModel" and item.model is not None:
                created_models.add((app, item.model.lower()))
        for change in migration.changes:
            target = Target(change, app)
            is_new = False
            if change.table is not None:
                table = Database.key(change.schema, change.table)
                target.tables = tables.of(None, table)
                original = target.tables[0]
                made = after.database.tables.get(original)
                # A table that was only ever altered is incomplete, not new.
                is_new = (
                    original not in before.database.tables and made is not None and made.complete
                )
                if change.column is not None:
                    target.column = columns.of(original, change.column)[0]
                    if (original, target.column) in created:
                        is_new = True
                    if change.operation in (
                        Operation.ADD_REQUIRED_COLUMN,
                        Operation.ADD_OPTIONAL_COLUMN,
                    ):
                        created.add((original, change.column))
                    if change.new_column is not None:
                        columns.rename(original, change.column, change.new_column)
                if change.new_table is not None:
                    tables.rename(None, table, Database.key(change.schema, change.new_table))
            if change.model is not None:
                target.models = models.of(app, change.model.lower())
                first = target.models[0]
                is_new = is_new or (app, first) in created_models
                if change.field is not None:
                    target.field = fields.of((app, first), change.field)[0]
                    if change.new_field is not None:
                        fields.rename((app, first), change.field, change.new_field)
                known = before.models.get((app or "", first))
                spelled = known.name if known is not None else change.model
                target.models = [spelled, *target.models[1:]]
                if change.new_model is not None:
                    models.rename(app, change.model.lower(), change.new_model.lower())
            if is_new or change.operation is Operation.ADD_OPTIONAL_COLUMN:
                continue
            targets.append(target)
    for target in targets:
        _settle(target, tables, models, after)
    return targets


def _settle(target: Target, tables: _Names, models: _Names, after: ProjectState) -> None:
    """Work out whether the old names still mean something after the last migration.

    Removing ``a`` and renaming ``b`` to ``a`` leaves an ``a`` behind, so its uses still work.
    """
    change = target.change
    if not target.removes_a_name:
        return
    # Names the table got later in the same set of migrations count too.
    for (_, _name), history in tables.history.items():
        if target.tables and history[0] == target.tables[0]:
            target.tables = history
    for (app, _name), history in models.history.items():
        if target.models and app == target.app and history[0] == target.models[0].lower():
            target.models = [target.models[0], *history[1:]]
    if change.scope is not Scope.STATE and target.tables:
        if target.is_column:
            present = any(
                target.column in after.database.tables[name].columns
                for name in target.tables
                if name in after.database.tables
            )
            target.gone_from_database = target.column is not None and not present
        else:
            target.tables = [n for n in target.tables if n not in after.database.tables]
            target.gone_from_database = bool(target.tables)
    if change.scope is not Scope.DATABASE and target.app is not None and target.models:
        known = [after.models[key] for key in target.model_keys if key in after.models]
        if target.is_column:
            renamed = change.operation is Operation.DROP_COLUMN or change.new_field is not None
            present = any(target.field in model.fields for model in known)
            target.gone_from_state = target.field is not None and renamed and not present
        elif change.operation is Operation.DROP_TABLE or change.new_model is not None:
            kept = [n for n in target.models if (target.app, n.lower()) not in after.models]
            target.gone_from_state = bool(kept)
            target.models = kept or target.models
