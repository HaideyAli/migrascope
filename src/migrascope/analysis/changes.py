"""What a set of new migrations takes away, in terms of the names the code used before them."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from migrascope.core.types import (
    ANY_TABLE,
    Operation,
    ParsedMigration,
    Reference,
    ReferenceKind,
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
    # Join tables of many-to-many fields that disappear along with the field or model.
    join_tables: list[str] = field(default_factory=list)
    column: str | None = None
    field: str | None = None
    # Whether SQL, and Django code, can no longer use the old name once all migrations ran.
    gone_from_database: bool = False
    gone_from_state: bool = False
    # The old name exists again, but now stands for something else.
    reused: bool = False
    # Name of the table before the new migrations.
    original_table: str | None = None
    # Whether an INSERT had to set the column before the new migrations. None if unknown.
    was_required: bool | None = None
    # Django stops tracking the column, but the database still demands a value for it.
    left_required: bool = False
    # The same set of migrations also creates it, so only new code can be using it.
    short_lived: bool = False

    @property
    def removes_a_name(self) -> bool:
        return self.change.operation in REMOVES_A_NAME

    @property
    def model_keys(self) -> list[tuple[str, str]]:
        return [(self.app, name.lower()) for name in self.models] if self.app else []

    @property
    def label(self) -> str:
        """The changed thing, by its original name."""
        base = self.original_table or (self.models[0] if self.models else ANY_TABLE)
        return f"{base}.{self.column or self.field}" if self.is_column else base

    @property
    def is_column(self) -> bool:
        return self.change.operation not in (Operation.DROP_TABLE, Operation.RENAME_TABLE)

    def is_used_by(self, reference: Reference) -> bool:
        """Whether ``reference`` names what this change takes away or alters."""
        in_database = self.gone_from_database or not self.removes_a_name
        # SQL never sees Django's names, only the database's.
        in_state = (self.gone_from_state or not self.removes_a_name) and (
            reference.kind is not ReferenceKind.SQL
        )
        if in_database and reference.table in self.join_tables:
            return True
        if not self.is_column:
            return (in_database and reference.table in self.tables) or (
                in_state and self._same_model(reference)
            )
        same_column = self.column is not None and reference.column == self.column
        if in_database and same_column and reference.table in (*self.tables, ANY_TABLE):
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

    def current(self, scope: Any, original: str) -> str | None:
        """What ``original`` is called now, if it was renamed."""
        for (where, name), names in self.history.items():
            if where == scope and names[0] == original:
                return name
        return None

    def rename(self, scope: Any, old: str, new: str) -> None:
        names = self.of(scope, old)
        self.history.pop((scope, old), None)
        self.history[scope, new] = [*names, new]


def trace(
    before: ProjectState, migrations: list[tuple[ParsedMigration, str | None]], after: ProjectState
) -> list[Target]:
    """Every change that can affect code written for ``before``.

    Changes to tables and columns that these same migrations create are left out, unless they
    take a name away again. New code may have been written while the name existed.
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
                original = target.original_table = target.tables[0]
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
            _add_context(target, before, after)
            if change.operation is Operation.ADD_OPTIONAL_COLUMN:
                continue
            if is_new and not target.removes_a_name:
                continue
            target.short_lived = is_new
            targets.append(target)
    for target in targets:
        _settle(target, _Renames(tables, columns, models, fields), after)
    return [target for target in targets if not (target.short_lived and target.reused)]


@dataclass(slots=True)
class _Renames:
    tables: _Names
    columns: _Names
    models: _Names
    fields: _Names


def _add_context(target: Target, before: ProjectState, after: ProjectState) -> None:
    """Facts about the old schema that decide what else the change affects."""
    change = target.change
    table = before.database.tables.get(target.original_table or "")
    column = table.columns.get(target.column or "") if table is not None else None
    if column is not None and column.nullable is not None:
        target.was_required = column.required
    if change.operation is Operation.DROP_COLUMN and change.scope is Scope.STATE:
        kept = [
            after.database.tables[name].columns.get(target.column or "")
            for name in target.tables
            if name in after.database.tables
        ]
        target.left_required = any(item is not None and item.required for item in kept)
    if not target.removes_a_name or change.scope is Scope.STATE or not target.models:
        return
    model = before.models.get((target.app or "", target.models[0].lower()))
    for name, item in model.fields.items() if model is not None else ():
        affected = not target.is_column or name == (target.field or "").lower()
        if affected and item.join_table and item.join_table not in after.database.tables:
            target.join_tables.append(item.join_table)


def _settle(target: Target, renames: _Renames, after: ProjectState) -> None:
    """Work out whether the old names still mean the same thing after the last migration.

    Removing ``a`` and renaming ``b`` to ``a`` leaves an ``a`` behind, so its uses still run, but
    on different data. Renaming ``a`` and then renaming it back changes nothing.
    """
    change = target.change
    if not target.removes_a_name:
        return
    drops = change.operation in (Operation.DROP_COLUMN, Operation.DROP_TABLE)
    # Names the table got later in the same set of migrations count too.
    if target.tables:
        latest = renames.tables.current(None, target.tables[0])
        if latest is not None:
            target.tables = renames.tables.of(None, latest)
    if target.models:
        latest = renames.models.current(target.app, target.models[0].lower())
        if latest is not None:
            names = renames.models.of(target.app, latest)
            target.models = [target.models[0], *names[1:]]

    if change.scope is not Scope.STATE and target.tables:
        original = target.tables[0]
        if target.is_column and target.column is not None:
            present = any(
                target.column in after.database.tables[name].columns
                for name in target.tables
                if name in after.database.tables
            )
            back = renames.columns.current(original, target.column) == target.column
            target.reused = present and (drops or not back)
            target.gone_from_database = not present or target.reused
        elif not target.is_column:
            present = original in after.database.tables
            back = renames.tables.current(None, original) == original
            target.reused = present and (drops or not back)
            target.gone_from_database = not present or target.reused
            if not target.reused:
                target.tables = [n for n in target.tables if n not in after.database.tables]
        target.gone_from_database = target.gone_from_database or bool(target.join_tables)

    if change.scope is not Scope.DATABASE and target.app is not None and target.models:
        first = target.models[0].lower()
        if target.is_column and target.field is not None:
            renamed = drops or change.new_field is not None
            known = [after.models[key] for key in target.model_keys if key in after.models]
            present = any(target.field.lower() in model.fields for model in known)
            now = renames.fields.current((target.app, first), target.field)
            reused = present and renamed and (drops or now != target.field)
            target.gone_from_state = renamed and (not present or reused)
            target.reused = target.reused or reused
        elif not target.is_column and (drops or change.new_model is not None):
            present = (target.app, first) in after.models
            reused = present and (drops or renames.models.current(target.app, first) != first)
            target.gone_from_state = not present or reused
            target.reused = target.reused or reused
            if not reused:
                kept = [n for n in target.models if (target.app, n.lower()) not in after.models]
                target.models = kept or target.models
