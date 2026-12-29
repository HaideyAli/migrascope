"""PostgreSQL migrations to SchemaChange."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.errors import SqlglotError
from sqlglot.tokenizer_core import Token, TokenType

from migrascope.core.types import (
    Ignored,
    Location,
    Operation,
    ParsedMigration,
    SchemaChange,
    Scope,
    Unresolved,
)
from migrascope.schema.state import Column, Database, Table

# SQLGlot warns whenever it falls back to Command. Those become Unresolved records here.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_DOWN_SECTION = re.compile(
    r"^[ \t]*--[ \t]*(?:\+goose|\+migrate|migrate:)[ \t]*down\b", re.IGNORECASE | re.MULTILINE
)

type _LineMapper = Callable[[int], Location]

# PostgreSQL accepts the numbered spellings too, which SQLGlot treats as custom types.
_AUTO_TYPES = {"SERIAL", "SMALLSERIAL", "BIGSERIAL", "SERIAL2", "SERIAL4", "SERIAL8"}
_DATABASE_FILLED = (
    exp.GeneratedAsIdentityColumnConstraint,
    exp.ComputedColumnConstraint,
    exp.GeneratedAsRowColumnConstraint,
)
# Parsed statements that cannot invalidate an existing reference.
_HARMLESS = (
    exp.Query,
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Create,
    exp.Comment,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Set,
    exp.Analyze,
)
_HARMLESS_DROPS = {"INDEX", "CONSTRAINT"}

# Constraints that give a column a value when an INSERT leaves it out.
_FILLED = (
    exp.DefaultColumnConstraint,
    exp.GeneratedAsIdentityColumnConstraint,
    exp.ComputedColumnConstraint,
)


def parse_sql(
    sql: str,
    path: str,
    *,
    first_line: int = 1,
    single_line: bool = False,
    database: Database | None = None,
) -> ParsedMigration:
    """Parse a PostgreSQL script.

    ``first_line`` is where the script starts in ``path``. ``single_line`` pins every
    result to it, for SQL embedded in a string whose newlines are not source newlines.
    ``database`` is updated in place with every change that could be read.
    """
    result = ParsedMigration(path)
    # Tools such as goose and dbmate keep the undo script in the same file.
    undo = _DOWN_SECTION.search(sql)
    if undo is not None:
        sql = sql[: undo.start()]
    dialect = Postgres()

    def at(line: int) -> Location:
        return Location(path, first_line if single_line else first_line + line - 1)

    try:
        tokens = dialect.tokenize(sql)
    except SqlglotError as error:
        result.unresolved.append(
            Unresolved(location=at(1), reason=f"cannot tokenize SQL: {first_line_of(error)}")
        )
        return result

    # Parsing statement by statement keeps one bad statement from hiding the others.
    for statement in split_statements(tokens):
        start = at(statement[0].line)
        try:
            nodes = dialect.parser().parse(statement, sql)
        except (SqlglotError, RecursionError) as error:
            result.unresolved.append(
                Unresolved(location=start, reason=f"cannot parse SQL: {first_line_of(error)}")
            )
            continue
        for node in nodes:
            if node is not None:
                _Statement(result, sql, start, at, database).visit(node)
    return result


def split_statements(tokens: list[Token]) -> Iterator[list[Token]]:
    current: list[Token] = []
    for token in tokens:
        if token.token_type is TokenType.SEMICOLON:
            if current:
                yield current
            current = []
        else:
            current.append(token)
    if current:
        yield current


def first_line_of(error: Exception) -> str:
    message = (str(error).splitlines() or [type(error).__name__])[0]
    # SQLGlot names one of several missing keywords, not always the same one.
    return re.sub(r"Required keyword: '\w+' missing", "Required keyword missing", message)


def identifier_name(node: exp.Expr | None) -> str | None:
    """Identifier text as PostgreSQL stores it: unquoted names fold to lower case."""
    if node is None:
        return None
    identifier = node if isinstance(node, exp.Identifier) else node.find(exp.Identifier)
    if identifier is None:
        return None
    text = str(identifier.this)
    return text if identifier.args.get("quoted") else text.lower()


def _forbids_null(kind: object) -> bool:
    if isinstance(kind, exp.NotNullColumnConstraint):
        return not kind.args.get("allow_null")
    return isinstance(kind, exp.PrimaryKeyColumnConstraint)


def _never_null(kinds: list[object], type_name: str | None) -> bool:
    """Serial and identity columns are NOT NULL without saying so."""
    return type_name in _AUTO_TYPES or any(
        _forbids_null(k) or isinstance(k, exp.GeneratedAsIdentityColumnConstraint) for k in kinds
    )


def _schema(table: exp.Expr) -> str | None:
    return identifier_name(table.args.get("db"))


def _is_null(node: exp.Expr) -> bool:
    while isinstance(node, exp.Cast | exp.Paren):
        node = node.this
    return isinstance(node, exp.Null)


class _Statement:
    def __init__(
        self,
        result: ParsedMigration,
        sql: str,
        start: Location,
        at: _LineMapper,
        database: Database | None,
    ) -> None:
        self.database = database if database is not None else Database()
        self.result = result
        self.sql = sql
        self.start = start
        self.at = at

    def visit(self, node: exp.Expr) -> None:
        if isinstance(node, exp.Command):
            words = f"{node.name} {node.text('expression')}"
            self._unresolved(node.name.upper(), f"unsupported SQL: {' '.join(words.split())[:80]}")
        elif isinstance(node, exp.Alter):
            self._alter(node)
        elif isinstance(node, exp.Drop):
            self._drop(node)
        elif isinstance(node, exp.Create) and str(node.args.get("kind")).upper() == "TABLE":
            self._create_table(node)
        elif isinstance(node, _HARMLESS):
            self._ignored(node.key.upper())
        else:
            self._unresolved(node.key.upper(), "statement type is not analyzed")

    def _create_table(self, node: exp.Create) -> None:
        self._ignored("CREATE")
        definition = node.this
        table = definition.this if isinstance(definition, exp.Schema) else definition
        name = identifier_name(table.this)
        if name is None:
            return
        key = self.database.key(identifier_name(table.args.get("db")), name)
        if key in self.database.tables and node.args.get("exists"):
            return
        # LIKE, INHERITS and AS SELECT bring in columns that are not listed here.
        created = Table(complete=isinstance(definition, exp.Schema) and node.expression is None)
        for item in definition.expressions if isinstance(definition, exp.Schema) else []:
            if isinstance(item, exp.ColumnDef):
                kinds = [c.args.get("kind") for c in item.args.get("constraints") or []]
                dtype = item.args.get("kind")
                created.columns[identifier_name(item.this) or ""] = Column(
                    dtype.sql(dialect="postgres") if dtype is not None else None,
                    not _never_null(
                        kinds, dtype.sql(dialect="postgres").upper() if dtype is not None else None
                    ),
                    filled=any(isinstance(kind, _FILLED) for kind in kinds)
                    or (dtype is not None and "SERIAL" in dtype.sql(dialect="postgres").upper()),
                )
            elif isinstance(item, exp.LikeProperty):
                created.complete = False
        for key_constraint in definition.find_all(exp.PrimaryKey):
            for column in key_constraint.expressions:
                if (known := created.columns.get(identifier_name(column) or "")) is not None:
                    known.nullable = False
        if node.args.get("properties"):
            created.complete = created.complete and not node.find(exp.InheritsProperty)
        self.database.tables[key] = created

    def _alter(self, node: exp.Alter) -> None:
        kind = str(node.args.get("kind") or "").upper()
        if kind != "TABLE":
            self._unresolved(f"ALTER {kind}", "only ALTER TABLE is analyzed")
            return
        table = node.this
        for action in node.args.get("actions") or []:
            self._action(table, action)

    def _action(self, table: exp.Expr, action: exp.Expr) -> None:
        if isinstance(action, exp.RenameColumn):
            self._change(
                Operation.RENAME_COLUMN,
                action.this,
                table,
                column=identifier_name(action.this),
                new_column=identifier_name(action.args["to"]),
            )
        elif isinstance(action, exp.AlterRename):
            self._change(
                Operation.RENAME_TABLE, table, table, new_table=identifier_name(action.this)
            )
        elif isinstance(action, exp.Drop):
            # DROP CONSTRAINT and DROP COLUMN share this node.
            kind = str(action.args.get("kind") or "").upper()
            if kind == "COLUMN":
                for column in action.args.get("tables") or []:
                    self._change(
                        Operation.DROP_COLUMN, column, table, column=identifier_name(column)
                    )
            elif kind in _HARMLESS_DROPS:
                self._ignored(f"DROP {kind}")
            else:
                self._unresolved(f"DROP {kind}", "unsupported ALTER TABLE action")
        elif isinstance(action, exp.AlterColumn):
            self._alter_column(table, action)
        elif isinstance(action, exp.ColumnDef):
            self._add_column(table, action)
        elif isinstance(action, exp.AddConstraint):
            # A primary key makes its columns NOT NULL.
            for key in action.find_all(exp.PrimaryKey):
                for column in key.expressions:
                    self._change(
                        Operation.SET_NOT_NULL, column, table, column=identifier_name(column)
                    )
            self._ignored("ADD CONSTRAINT")
        else:
            self._unresolved(action.key.upper(), "unsupported ALTER TABLE action")

    def _alter_column(self, table: exp.Expr, action: exp.AlterColumn) -> None:
        column = identifier_name(action.this)
        dtype = action.args.get("dtype")
        if dtype is not None:
            self._change(
                Operation.CHANGE_TYPE,
                action.this,
                table,
                column=column,
                new_type=dtype.sql(dialect="postgres"),
                unknown=("old_type",),
            )
        # allow_null is False for SET NOT NULL and absent when nullability is untouched.
        # DROP NOT NULL also sets drop=True, which does not mean the column is dropped.
        elif action.args.get("allow_null") is True:
            # Not a tracked change, but the snapshot has to show it.
            known = self.database.find(_schema(table), identifier_name(table.this) or "")
            if known is not None and column in known.columns:
                known.columns[column].nullable = True
            self._ignored("ALTER COLUMN")
        elif action.args.get("allow_null") is False:
            self._change(Operation.SET_NOT_NULL, action.this, table, column=column)
        else:
            self._ignored("ALTER COLUMN")

    def _add_column(self, table: exp.Expr, column: exp.ColumnDef) -> None:
        known = self.database.find(_schema(table), identifier_name(table.this) or "")
        if column.args.get("exists") and known and identifier_name(column.this) in known.columns:
            self._ignored("ADD COLUMN IF NOT EXISTS")
            return
        kinds = [c.args.get("kind") for c in column.args.get("constraints") or []]
        dtype = column.args.get("kind")
        type_name = dtype.sql(dialect="postgres").upper() if dtype is not None else None
        required = any(_forbids_null(k) for k in kinds)
        filled = type_name in _AUTO_TYPES or any(
            isinstance(k, _DATABASE_FILLED)
            or (isinstance(k, exp.DefaultColumnConstraint) and not _is_null(k.this))
            for k in kinds
        )
        self._change(
            Operation.ADD_REQUIRED_COLUMN
            if required and not filled
            else Operation.ADD_OPTIONAL_COLUMN,
            column.this,
            table,
            column=identifier_name(column.this),
            new_type=dtype.sql(dialect="postgres") if dtype is not None else None,
            nullable=not required and not _never_null(kinds, type_name),
        )

    def _drop(self, node: exp.Drop) -> None:
        kind = str(node.args.get("kind") or "").upper()
        if kind == "TABLE":
            for table in node.args.get("tables") or []:
                self._change(Operation.DROP_TABLE, table, table)
        elif kind in _HARMLESS_DROPS:
            self._ignored(f"DROP {kind}")
        else:
            self._unresolved(f"DROP {kind}", "only DROP TABLE is analyzed")

    def _change(
        self,
        operation: Operation,
        anchor: exp.Expr,
        table: exp.Expr,
        *,
        new_table: str | None = None,
        column: str | None = None,
        new_column: str | None = None,
        new_type: str | None = None,
        unknown: tuple[str, ...] = (),
        nullable: bool | None = None,
    ) -> None:
        schema, name = identifier_name(table.args.get("db")), identifier_name(table.this)
        known = self.database.find(schema, name) if name is not None else None
        before = known.columns.get(column) if known is not None and column is not None else None
        old_type = None
        if before is not None and before.type is not None and "old_type" in unknown:
            old_type = before.type
            unknown = tuple(u for u in unknown if u != "old_type")
        change = SchemaChange(
            operation=operation,
            location=self._locate(anchor),
            scope=Scope.DATABASE,
            schema=schema,
            table=name,
            old_type=old_type,
            new_table=new_table,
            column=column,
            new_column=new_column,
            new_type=new_type,
            unknown=unknown,
        )
        self.result.changes.append(change)
        self.database.apply(change, nullable=nullable)

    def _locate(self, anchor: exp.Expr) -> Location:
        # Positions live on the identifier; "line" and "col" refer to the token's end.
        identifier = anchor if isinstance(anchor, exp.Identifier) else anchor.find(exp.Identifier)
        offset = identifier.meta.get("start") if identifier is not None else None
        if offset is None:
            return self.start
        return self.at(self.sql.count("\n", 0, offset) + 1)

    def _unresolved(self, operation: str, reason: str) -> None:
        self.result.unresolved.append(
            Unresolved(location=self.start, reason=reason, operation=operation)
        )

    def _ignored(self, operation: str) -> None:
        self.result.ignored.append(Ignored(location=self.start, operation=operation))
