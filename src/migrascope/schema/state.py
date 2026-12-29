"""The schema as it stands after a sequence of migrations.

Django tracks models separately from the database, and SeparateDatabaseAndState lets the two
drift apart, so both are kept.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from operator import attrgetter

from migrascope.core.types import Operation, SchemaChange, Scope


@dataclass(slots=True)
class Column:
    type: str | None = None
    # None when the migration does not say.
    nullable: bool | None = None
    # The database fills it in when an INSERT leaves it out.
    filled: bool = False

    @property
    def required(self) -> bool:
        """Whether an INSERT that omits it is known to fail."""
        return self.nullable is False and not self.filled


@dataclass(slots=True)
class Table:
    columns: dict[str, Column] = field(default_factory=dict)
    # False if part of the definition could not be read, so a missing column proves nothing.
    complete: bool = True

    def copy(self) -> Table:
        columns = {name: Column(*_COLUMN(column)) for name, column in self.columns.items()}
        return Table(columns, self.complete)


@dataclass(slots=True)
class Database:
    tables: dict[str, Table] = field(default_factory=dict)

    def copy(self) -> Database:
        return Database({name: table.copy() for name, table in self.tables.items()})

    @staticmethod
    def key(schema: str | None, table: str) -> str:
        return table if schema in (None, "public") else f"{schema}.{table}"

    def find(self, schema: str | None, table: str) -> Table | None:
        return self.tables.get(self.key(schema, table))

    def apply(self, change: SchemaChange, *, nullable: bool | None = None) -> None:
        if change.scope is Scope.STATE or change.table is None:
            return
        name = self.key(change.schema, change.table)
        if change.operation is Operation.DROP_TABLE:
            self.tables.pop(name, None)
            return
        if change.operation is Operation.RENAME_TABLE:
            if name in self.tables and change.new_table is not None:
                self.tables[self.key(change.schema, change.new_table)] = self.tables.pop(name)
            return
        if change.column is None:
            return
        # A table nobody was seen creating is still worth tracking, but not as complete.
        columns = self.tables.setdefault(name, Table(complete=False)).columns
        match change.operation:
            case Operation.DROP_COLUMN:
                columns.pop(change.column, None)
            case Operation.RENAME_COLUMN:
                if change.new_column is not None:
                    columns[change.new_column] = columns.pop(change.column, Column())
            case Operation.CHANGE_TYPE:
                columns.setdefault(change.column, Column()).type = change.new_type
            case Operation.SET_NOT_NULL:
                columns.setdefault(change.column, Column()).nullable = False
            case Operation.ADD_REQUIRED_COLUMN | Operation.ADD_OPTIONAL_COLUMN:
                optional = change.operation is Operation.ADD_OPTIONAL_COLUMN
                columns[change.column] = Column(change.new_type, nullable, filled=optional)


@dataclass(slots=True)
class Field:
    column: str | None
    type: str | None = None
    nullable: bool | None = None
    many_to_many: bool = False
    # Set through db_column, so it survives a field rename.
    explicit: bool = False
    # The column name rests on a convention this field class may not follow.
    assumed: bool = False
    # Related model as written in the migration, such as "shop.Customer".
    target: str | None = None
    related_name: str | None = None
    # The database fills it in when an INSERT leaves it out.
    filled: bool = False
    # Join table Django creates for a many-to-many field without a through model.
    join_table: str | None = None


@dataclass(slots=True)
class Model:
    name: str
    table: str | None = None
    # Set through db_table, so it survives a model rename.
    explicit: bool = False
    # Proxy or unmanaged: Django never touches a table for it.
    unmanaged: bool = False
    # False unless its CreateModel was read in full.
    complete: bool = False
    fields: dict[str, Field] = field(default_factory=dict)

    def copy(self) -> Model:
        copied = Model(*_MODEL(self))
        copied.fields = {name: Field(*_FIELD(item)) for name, item in self.fields.items()}
        return copied


@dataclass(slots=True)
class ProjectState:
    """Models by (app label, lower-case name), plus the database behind them."""

    models: dict[tuple[str, str], Model] = field(default_factory=dict)
    database: Database = field(default_factory=Database)

    def copy(self) -> ProjectState:
        """Every object is new, as with ``deepcopy``, which takes ten times as long."""
        return ProjectState({k: m.copy() for k, m in self.models.items()}, self.database.copy())


_COLUMN = attrgetter(*(f.name for f in fields(Column)))
_FIELD = attrgetter(*(f.name for f in fields(Field)))
_MODEL = attrgetter(*(f.name for f in fields(Model)))
