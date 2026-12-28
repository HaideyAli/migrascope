"""PostgreSQL migrations to SchemaChange."""

from __future__ import annotations

import logging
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

# SQLGlot warns whenever it falls back to Command. Those become Unresolved records here.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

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


def parse_sql(
    sql: str, path: str, *, first_line: int = 1, single_line: bool = False
) -> ParsedMigration:
    """Parse a PostgreSQL script.

    ``first_line`` is where the script starts in ``path``. ``single_line`` pins every
    result to it, for SQL embedded in a string whose newlines are not source newlines.
    """
    result = ParsedMigration(path)
    dialect = Postgres()

    def at(line: int) -> Location:
        return Location(path, first_line if single_line else first_line + line - 1)

    try:
        tokens = dialect.tokenize(sql)
    except SqlglotError as error:
        result.unresolved.append(
            Unresolved(location=at(1), reason=f"cannot tokenize SQL: {_first_line(error)}")
        )
        return result

    # Parsing statement by statement keeps one bad statement from hiding the others.
    for statement in _split(tokens):
        start = at(statement[0].line)
        try:
            nodes = dialect.parser().parse(statement, sql)
        except (SqlglotError, RecursionError) as error:
            result.unresolved.append(
                Unresolved(location=start, reason=f"cannot parse SQL: {_first_line(error)}")
            )
            continue
        for node in nodes:
            if node is not None:
                _Statement(result, sql, start, at).visit(node)
    return result


def _split(tokens: list[Token]) -> Iterator[list[Token]]:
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


def _first_line(error: Exception) -> str:
    return (str(error).splitlines() or [type(error).__name__])[0]


def _name(node: exp.Expr | None) -> str | None:
    """Identifier text as PostgreSQL stores it: unquoted names fold to lower case."""
    if node is None:
        return None
    identifier = node if isinstance(node, exp.Identifier) else node.find(exp.Identifier)
    if identifier is None:
        return None
    text = str(identifier.this)
    return text if identifier.args.get("quoted") else text.lower()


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
    ) -> None:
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
        elif isinstance(node, _HARMLESS):
            self._ignored(node.key.upper())
        else:
            self._unresolved(node.key.upper(), "statement type is not analyzed")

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
                column=_name(action.this),
                new_column=_name(action.args["to"]),
            )
        elif isinstance(action, exp.AlterRename):
            self._change(Operation.RENAME_TABLE, table, table, new_table=_name(action.this))
        elif isinstance(action, exp.Drop):
            # DROP CONSTRAINT and DROP COLUMN share this node.
            kind = str(action.args.get("kind") or "").upper()
            if kind == "COLUMN":
                for column in action.args.get("tables") or []:
                    self._change(Operation.DROP_COLUMN, column, table, column=_name(column))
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
                    self._change(Operation.SET_NOT_NULL, column, table, column=_name(column))
            self._ignored("ADD CONSTRAINT")
        else:
            self._unresolved(action.key.upper(), "unsupported ALTER TABLE action")

    def _alter_column(self, table: exp.Expr, action: exp.AlterColumn) -> None:
        column = _name(action.this)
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
        elif action.args.get("allow_null") is False:
            self._change(Operation.SET_NOT_NULL, action.this, table, column=column)
        else:
            self._ignored("ALTER COLUMN")

    def _add_column(self, table: exp.Expr, column: exp.ColumnDef) -> None:
        kinds = [c.args.get("kind") for c in column.args.get("constraints") or []]
        dtype = column.args.get("kind")
        type_name = dtype.sql(dialect="postgres").upper() if dtype is not None else None
        required = any(
            isinstance(k, exp.PrimaryKeyColumnConstraint)
            or (isinstance(k, exp.NotNullColumnConstraint) and not k.args.get("allow_null"))
            for k in kinds
        )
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
            column=_name(column.this),
            new_type=dtype.sql(dialect="postgres") if dtype is not None else None,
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
    ) -> None:
        self.result.changes.append(
            SchemaChange(
                operation=operation,
                location=self._locate(anchor),
                scope=Scope.DATABASE,
                schema=_name(table.args.get("db")),
                table=_name(table.this),
                new_table=new_table,
                column=column,
                new_column=new_column,
                new_type=new_type,
                unknown=unknown,
            )
        )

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
