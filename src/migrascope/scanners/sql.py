"""Table and column references in SQL, resolved against the schema."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.errors import SqlglotError

from migrascope.core.types import (
    ALL_COLUMNS,
    Access,
    Confidence,
    Location,
    Reference,
    ReferenceKind,
    Unresolved,
)
from migrascope.migrations.sql import first_line_of, identifier_name, split_statements
from migrascope.schema.state import Database

_DML = (exp.Insert, exp.Update, exp.Delete, exp.Merge)
_NO_REFERENCES = (exp.Transaction, exp.Commit, exp.Rollback, exp.Set, exp.Comment, exp.Use)
# psql commands such as \connect are not SQL and would stop the tokenizer.
_PSQL_COMMAND = re.compile(r"^[ \t]*\\.*$", re.MULTILINE)


@dataclass(slots=True)
class SqlScan:
    references: list[Reference] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)


def scan_sql(
    sql: str,
    path: str,
    database: Database,
    *,
    line_of: Callable[[int], int] | None = None,
    symbol: str | None = None,
    aliases: bool = True,
) -> SqlScan:
    """Find what ``sql`` refers to.

    ``line_of`` maps an offset in ``sql`` to a line in ``path``, for SQL inside another
    language's strings.
    """
    result = SqlScan()

    def default_line(offset: int) -> int:
        return sql.count("\n", 0, offset) + 1

    locate = line_of or default_line

    def unresolved(offset: int, reason: str, operation: str | None = None) -> None:
        location = Location(path, locate(offset))
        result.unresolved.append(Unresolved(location=location, reason=reason, operation=operation))

    def blank(match: re.Match[str]) -> str:
        if re.match(r"\s*\\i(r|nclude)?\b", match.group()):
            unresolved(match.start(), "psql include is not followed")
        return " " * len(match.group())

    text = _PSQL_COMMAND.sub(blank, sql)
    dialect = Postgres()
    try:
        tokens = dialect.tokenize(text)
    except SqlglotError as error:
        unresolved(0, f"cannot tokenize SQL: {first_line_of(error)}")
        return result
    for statement in split_statements(tokens):
        start = statement[0].start
        try:
            nodes = dialect.parser().parse(statement, text)
        except (SqlglotError, RecursionError) as error:
            unresolved(start, f"cannot parse SQL: {first_line_of(error)}")
            continue
        for node in nodes:
            if node is not None:
                resolver = _Resolver(result, path, database, locate, start, symbol, aliases)
                try:
                    resolver.statement(node)
                except (AttributeError, TypeError, RecursionError) as error:
                    # One statement of an unexpected shape must not end the whole scan.
                    unresolved(start, f"cannot analyze this statement: {type(error).__name__}")
    return result


# Column names, each with the table it was passed through from by SELECT *, if any.
type _Columns = dict[str, str | None]


@dataclass(slots=True)
class _Source:
    """Something named in FROM: a real table, or a subquery, CTE or function."""

    table: str | None
    # None when the columns are not known, so any name could belong to it.
    columns: _Columns | None


@dataclass(slots=True)
class _Scope:
    parent: _Scope | None
    ctes: dict[str, _Columns | None]
    sources: dict[str, _Source] = field(default_factory=dict)
    # Names given in SELECT, which ORDER BY may refer to.
    aliases: set[str] = field(default_factory=set)


class _Resolver:
    def __init__(
        self,
        result: SqlScan,
        path: str,
        database: Database,
        locate: Callable[[int], int],
        start: int,
        symbol: str | None,
        aliases: bool,
    ) -> None:
        self.aliases = aliases
        self.result = result
        self.path = path
        self.database = database
        self.locate = locate
        self.start = start
        self.symbol = symbol

    def statement(self, node: exp.Expr) -> None:
        if isinstance(node, exp.Command):
            words = " ".join(f"{node.name} {node.text('expression')}".split())
            self._unresolved(node, f"unsupported SQL: {words[:80]}")
        elif isinstance(node, (exp.Query | exp.Subquery | exp.Values, _DML)):
            self._query(node, None, {})
        elif isinstance(node, exp.Create):
            self._create(node)
        elif isinstance(node, exp.Copy):
            self._add_source_with_columns(node.this)
        elif isinstance(node, exp.Comment) and isinstance(node.this, exp.Column):
            self._column(node.this, _Scope(None, {}), Access.DEFINE)
        elif isinstance(node, exp.Alter | exp.Drop):
            self._definition(node)
        elif not isinstance(node, _NO_REFERENCES):
            self._query_parts(node, _Scope(None, {}))

    # Queries. Each returns the names of its output columns, or None if unknown.

    def _query(
        self, node: exp.Expr, parent: _Scope | None, ctes: dict[str, _Columns | None]
    ) -> _Columns | None:
        ctes = self._read_ctes(node, parent, ctes)
        if isinstance(node, exp.Subquery):
            columns = self._query(node.this, parent, ctes)
            return self._renamed(node, columns)
        if isinstance(node, exp.SetOperation):
            columns = self._query(node.this, parent, ctes)
            self._query(node.expression, parent, ctes)
            scope = _Scope(parent, ctes, {"": _Source(None, dict.fromkeys(columns or ()))})
            scope.aliases = set(columns or ())
            for key in ("order", "limit", "offset"):
                self._walk(node.args.get(key), scope)
            return columns
        if isinstance(node, exp.Select):
            return self._select(node, parent, ctes)
        if isinstance(node, exp.Insert):
            return self._insert(node, parent, ctes)
        if isinstance(node, exp.Update):
            return self._update(node, parent, ctes)
        if isinstance(node, exp.Delete):
            return self._delete(node, parent, ctes)
        if isinstance(node, exp.Merge):
            return self._merge(node, parent, ctes)
        self._query_parts(node, _Scope(parent, ctes))
        return None

    def _query_parts(self, node: exp.Expr, scope: _Scope) -> None:
        """Best effort for statements without special handling."""
        for table in node.find_all(exp.Table):
            if table.find_ancestor(exp.Query) is None:
                self._add_source(table, scope, Access.WRITE if table is node.this else Access.READ)
        for child in node.iter_expressions():
            self._walk(child, scope)

    def _read_ctes(
        self, node: exp.Expr, parent: _Scope | None, ctes: dict[str, _Columns | None]
    ) -> dict[str, _Columns | None]:
        with_ = node.args.get("with_") or node.args.get("with")
        if with_ is None:
            return ctes
        ctes = dict(ctes)
        for cte in with_.expressions:
            name = identifier_name(cte.args.get("alias")) or ""
            if with_.args.get("recursive"):
                ctes[name] = None
            ctes[name] = self._renamed(cte, self._query(cte.this, parent, ctes))
        return ctes

    @staticmethod
    def _renamed(node: exp.Expr, columns: _Columns | None) -> _Columns | None:
        """Apply a column list such as ``AS t(a, b)``."""
        alias = node.args.get("alias")
        listed = alias.args.get("columns") if isinstance(alias, exp.TableAlias) else None
        if not listed:
            return columns
        names = [identifier_name(c) or "" for c in listed]
        origins = list(columns.values()) if columns is not None else []
        return {n: origins[i] if i < len(origins) else None for i, n in enumerate(names)}

    def _select(
        self, node: exp.Select, parent: _Scope | None, ctes: dict[str, _Columns | None]
    ) -> _Columns | None:
        scope = _Scope(parent, ctes)
        from_ = node.args.get("from_") or node.args.get("from")
        if from_ is not None:
            self._add_source(from_.this, scope)
        self._add_joins(node, scope)

        columns: _Columns | None = {}
        for projection in node.expressions:
            if projection.is_star:
                expanded = self._expand_star(projection, scope)
                both = columns is not None and expanded is not None
                columns = {**(columns or {}), **(expanded or {})} if both else None
            elif name := _output_name(projection):
                scope.aliases.add(name)
                if columns is not None:
                    columns[name] = None
        handled = {"from_", "from", "joins", "laterals", "with_", "with"}
        for key, value in node.args.items():
            if key in handled:
                continue
            for item in value if isinstance(value, list) else [value]:
                if key in ("order", "group"):
                    self._ordering(item, scope, inputs_first=key == "group")
                else:
                    self._walk(item, scope)
        return columns

    def _ordering(self, node: object, scope: _Scope, *, inputs_first: bool) -> None:
        """ORDER BY and GROUP BY, where a bare name can mean an output column.

        Inside an expression it never does. GROUP BY prefers a real column of that name.
        """
        if not isinstance(node, exp.Expr):
            return
        for item in node.expressions:
            bare = item.this if isinstance(item, exp.Ordered) else item
            name = identifier_name(bare.this) if isinstance(bare, exp.Column) else None
            if name in scope.aliases and bare.args.get("table") is None:
                real = any(
                    s.columns is not None and name in s.columns for s in scope.sources.values()
                )
                if not (inputs_first and real):
                    continue
            self._walk(item, scope)
        for key, value in node.args.items():
            if key != "expressions":
                for part in value if isinstance(value, list) else [value]:
                    self._walk(part, scope)

    def _add_joins(self, node: exp.Expr, scope: _Scope) -> None:
        joins = [*(node.args.get("joins") or []), *(node.args.get("laterals") or [])]
        for join in joins:
            if not isinstance(join, exp.Join):
                self._add_source(join, scope)
                continue
            self._add_source(join.this, scope)
            for column in join.args.get("using") or []:
                name = identifier_name(column)
                for source in scope.sources.values():
                    if not name or source.table is None:
                        continue
                    if source.columns is None:
                        guess = "join column, on a table missing from the schema"
                        self._refer(column, source.table, name, Access.READ, guess, Confidence.LOW)
                    elif name in source.columns:
                        self._refer(column, source.table, name, Access.READ, "join column")
            if str(join.args.get("method") or "").upper() == "NATURAL":
                self._natural_join(join, scope)
        for join in joins:
            if isinstance(join, exp.Join):
                self._walk(join.args.get("on"), scope)

    def _natural_join(self, join: exp.Join, scope: _Scope) -> None:
        *left, right = scope.sources.values()
        for source in left:
            shared = right.columns or ()
            for name in [column for column in source.columns or () if column in shared]:
                for table in (source.table, right.table):
                    if table is not None:
                        self._refer(join, table, name, Access.READ, "shared by a natural join")

    def _add_source_with_columns(self, node: exp.Expr) -> None:
        """COPY t (a, b)."""
        scope = _Scope(None, {})
        self._add_source(node.this if isinstance(node, exp.Schema) else node, scope, Access.WRITE)
        for source in scope.sources.values():
            for column in node.expressions if isinstance(node, exp.Schema) else []:
                self._target_column(column, source, scope, Access.WRITE)

    def _add_source(self, node: exp.Expr, scope: _Scope, access: Access = Access.READ) -> None:
        alias = identifier_name(node.args.get("alias"))
        if isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier):
            name = identifier_name(node.this) or ""
            schema = identifier_name(node.args.get("db"))
            if schema is None and name in scope.ctes:
                scope.sources[alias or name] = _Source(None, scope.ctes[name])
            else:
                table = Database.key(schema, name)
                label = alias or name
                if label in scope.sources:
                    # The same table name in two schemas.
                    label = table
                scope.sources[label] = _Source(table, self._columns(table))
                self._refer(node.this, table, None, access, "table name")
            self._add_joins(node, scope)
        elif isinstance(node, exp.Subquery | exp.Lateral | exp.Paren):
            inner = node.this
            if isinstance(inner, exp.Subquery):
                inner = inner.this
            if isinstance(inner, exp.Table):
                # A parenthesized join shares the surrounding scope.
                self._add_source(inner, scope)
            elif isinstance(inner, (exp.Query, _DML)):
                # Only LATERAL may use its siblings, but allowing it always loses nothing.
                columns = self._renamed(node, self._query(inner, scope, scope.ctes))
                scope.sources[alias or f"#{len(scope.sources)}"] = _Source(None, columns)
            else:
                self._walk(inner, scope)
                scope.sources[alias or f"#{len(scope.sources)}"] = _Source(None, None)
            self._add_joins(node, scope)
        else:
            # Functions, VALUES and UNNEST: arguments may still name columns.
            for child in node.iter_expressions():
                if not isinstance(child, exp.TableAlias):
                    self._walk(child, scope)
            listed = self._renamed(node, None)
            scope.sources[alias or f"#{len(scope.sources)}"] = _Source(None, listed)

    def _expand_star(self, projection: exp.Expr, scope: _Scope) -> _Columns | None:
        qualifier = identifier_name(projection.args.get("table"))
        columns: _Columns = {}
        known = True
        for name, source in scope.sources.items():
            if qualifier is not None and name != qualifier:
                continue
            if source.table is not None:
                self._refer(
                    projection,
                    source.table,
                    ALL_COLUMNS,
                    Access.READ,
                    "every column",
                    Confidence.LOW,
                )
            if source.columns is None:
                known = False
                continue
            for column, origin in source.columns.items():
                columns[column] = source.table or origin
        return columns if known else None

    # Writes

    def _insert(
        self, node: exp.Insert, parent: _Scope | None, ctes: dict[str, _Columns | None]
    ) -> _Columns | None:
        scope = _Scope(parent, ctes)
        target = node.this
        listed = target.expressions if isinstance(target, exp.Schema) else []
        table_node = target.this if isinstance(target, exp.Schema) else target
        self._add_source(table_node, scope, Access.WRITE)
        source = next(iter(scope.sources.values()), _Source(None, None))
        if source.table is not None:
            names = tuple(identifier_name(c) or "" for c in listed) or (ALL_COLUMNS,)
            written = self.result.references[-1]
            self.result.references[-1] = replace(written, inserts=names)
            for column in listed:
                name = identifier_name(column)
                self._refer(column, source.table, name, Access.WRITE, "insert column")
            if not listed and not node.args.get("default"):
                self._refer(
                    table_node,
                    source.table,
                    ALL_COLUMNS,
                    Access.WRITE,
                    "insert without a column list",
                    Confidence.LOW,
                )
        if node.expression is not None:
            self._nested(node.expression, _Scope(parent, ctes))
        conflict = node.args.get("conflict")
        returning = replace(scope, sources=dict(scope.sources))
        if conflict is not None:
            scope.sources["excluded"] = source
            for column in conflict.args.get("conflict_keys") or []:
                self._target_column(column, source, scope, Access.READ)
            self._assignments(conflict.expressions, source, scope)
            self._walk(conflict.args.get("where"), scope)
        # "excluded" is not visible in RETURNING.
        return self._returning(node, returning)

    def _update(
        self, node: exp.Update, parent: _Scope | None, ctes: dict[str, _Columns | None]
    ) -> _Columns | None:
        scope = _Scope(parent, ctes)
        self._add_source(node.this, scope, Access.WRITE)
        target = next(iter(scope.sources.values()), _Source(None, None))
        from_ = node.args.get("from_") or node.args.get("from")
        if from_ is not None:
            self._add_source(from_.this, scope)
            self._add_joins(from_, scope)
        self._assignments(node.expressions, target, scope)
        self._walk(node.args.get("where"), scope)
        return self._returning(node, scope)

    def _merge(
        self, node: exp.Merge, parent: _Scope | None, ctes: dict[str, _Columns | None]
    ) -> _Columns | None:
        scope = _Scope(parent, ctes)
        self._add_source(node.this, scope, Access.WRITE)
        target = next(iter(scope.sources.values()), _Source(None, None))
        self._add_source(node.args["using"], scope)
        self._walk(node.args.get("on"), scope)
        whens = node.args.get("whens")
        for when in whens.expressions if whens is not None else []:
            self._walk(when.args.get("condition"), scope)
            action = when.args.get("then")
            if isinstance(action, exp.Update):
                self._assignments(action.expressions, target, scope)
            elif isinstance(action, exp.Insert):
                listed = action.this
                for column in listed.expressions if isinstance(listed, exp.Expr) else []:
                    self._target_column(column, target, scope, Access.WRITE)
                self._walk(action.expression, scope)
        return self._returning(node, scope)

    def _delete(
        self, node: exp.Delete, parent: _Scope | None, ctes: dict[str, _Columns | None]
    ) -> _Columns | None:
        scope = _Scope(parent, ctes)
        self._add_source(node.this, scope, Access.WRITE)
        using = node.args.get("using") or []
        for source in using if isinstance(using, list) else [using]:
            self._add_source(source, scope)
        self._walk(node.args.get("where"), scope)
        return self._returning(node, scope)

    def _assignments(self, items: list[exp.Expr], target: _Source, scope: _Scope) -> None:
        for item in items:
            if not isinstance(item, exp.EQ):
                self._walk(item, scope)
                continue
            left = item.this
            for column in left.expressions if isinstance(left, exp.Tuple) else [left]:
                self._target_column(column, target, scope, Access.WRITE)
            self._walk(item.expression, scope)

    def _target_column(
        self, node: exp.Expr, target: _Source, scope: _Scope, access: Access
    ) -> None:
        # The left side of SET always belongs to the updated table, whatever else is joined.
        column = node if isinstance(node, exp.Column) else node.find(exp.Column)
        name = identifier_name(column.this if column is not None else node)
        if target.table is not None and name is not None:
            self._refer(column or node, target.table, name, access, "column of the written table")

    def _returning(self, node: exp.Expr, scope: _Scope) -> _Columns | None:
        returning = node.args.get("returning")
        if returning is None:
            return {}
        names: _Columns = {}
        for item in returning.expressions:
            if item.is_star:
                return self._expand_star(item, scope)
            names[_output_name(item) or ""] = None
            self._walk(item, scope)
        return names

    # Definitions

    def _create(self, node: exp.Create) -> None:
        kind = str(node.args.get("kind") or "").upper()
        if kind == "INDEX" and isinstance(node.this, exp.Index):
            table = node.this.args.get("table")
            scope = _Scope(None, {})
            if table is not None:
                self._add_source(table, scope, Access.DEFINE)
            self._walk(node.this.args.get("params"), scope, access=Access.DEFINE)
            return
        if kind == "TABLE":
            self._definition(node.this)
        elif kind not in ("VIEW", "SCHEMA", "EXTENSION", "SEQUENCE", "TYPE", "DATABASE"):
            self._unresolved(node, f"CREATE {kind} is not analyzed")
            return
        if node.expression is not None:
            self._nested(node.expression, _Scope(None, {}))

    def _definition(self, node: exp.Expr) -> None:
        for table in node.find_all(exp.Table):
            name = identifier_name(table.this)
            kind = str(table.parent.args.get("kind") or "") if table.parent is not None else ""
            if name is None or kind.upper() in ("CONSTRAINT", "INDEX"):
                continue
            key = Database.key(identifier_name(table.args.get("db")), name)
            self._refer(table.this, key, None, Access.DEFINE, "definition")
            owner = table.parent
            if isinstance(owner, exp.Schema):
                items = owner.expressions
            elif isinstance(owner, exp.Alter):
                items = owner.args.get("actions") or []
            else:
                items = []
            for item in items:
                found: list[exp.Expr]
                if isinstance(item, exp.ColumnDef | exp.AlterColumn):
                    found = [item.this]
                    # USING and GENERATED expressions can name other columns.
                    found += [c.this for c in _own_nodes(item) if isinstance(c, exp.Column)]
                elif isinstance(item, exp.Identifier):
                    found = [item]
                else:
                    found = _constraint_columns(item)
                for column in found:
                    column_name = identifier_name(column)
                    self._refer(column, key, column_name, Access.DEFINE, "definition")

    # Expressions

    def _nested(self, node: exp.Expr, scope: _Scope) -> None:
        if isinstance(node, (exp.Query, _DML)):
            self._query(node, scope, scope.ctes)
        else:
            self._walk(node, scope)

    def _walk(
        self,
        node: object,
        scope: _Scope,
        *,
        access: Access = Access.READ,
    ) -> None:
        if not isinstance(node, exp.Expr):
            return
        stack = [node]
        while stack:
            current = stack.pop()
            if isinstance(current, (exp.Query, _DML)):
                self._query(current, scope, scope.ctes)
            elif isinstance(current, exp.Column):
                self._column(current, scope, access)
            else:
                stack.extend(current.iter_expressions(reverse=True))

    def _column(self, node: exp.Column, scope: _Scope, access: Access) -> None:
        name = identifier_name(node.this)
        if name is None:
            return
        qualifier = identifier_name(node.args.get("table")) if self.aliases else None
        level: _Scope | None = scope
        if qualifier is not None:
            schema = identifier_name(node.args.get("db"))
            while level is not None:
                source = level.sources.get(qualifier)
                if schema is not None:
                    wanted = Database.key(schema, qualifier)
                    source = next((s for s in level.sources.values() if s.table == wanted), None)
                if source is not None:
                    self._qualified(node, name, qualifier, source, access)
                    return
                level = level.parent
            table = Database.key(schema, qualifier)
            if schema is not None or self.database.tables.get(table) is not None:
                self._refer(node, table, name, access, "qualified by table name", Confidence.MEDIUM)
            else:
                self._unresolved(node, f"unknown table alias {qualifier}")
            return
        while level is not None:
            if self._unqualified(node, name, level, access):
                return
            level = level.parent
        tables = {s.table for s in scope.sources.values() if s.table is not None}
        if len(tables) == 1:
            # The schema disagrees, so either the code is stale or a migration was unreadable.
            resolution = "only table in the query, but the schema lacks this column"
            self._refer(node, tables.pop(), name, access, resolution, Confidence.LOW)
        elif tables:
            self._unresolved(node, f"column {name} is not in any table of the query")

    def _qualified(
        self, node: exp.Column, name: str, qualifier: str, source: _Source, access: Access
    ) -> None:
        if source.table is None:
            origin = (source.columns or {}).get(name)
            if origin is not None:
                self._refer(node, origin, name, access, f"through SELECT * in {qualifier}")
            return
        if source.columns is not None and name not in source.columns:
            resolution = f"qualified by {qualifier}, but the schema lacks this column"
            self._refer(node, source.table, name, access, resolution, Confidence.LOW)
            return
        self._refer(node, source.table, name, access, f"qualified by {qualifier}")

    def _unqualified(self, node: exp.Column, name: str, scope: _Scope, access: Access) -> bool:
        sources = list(scope.sources.values())
        owners = [s for s in sources if s.columns is not None and name in s.columns]
        if name in scope.sources and not owners:
            # A bare alias means the whole row.
            table = scope.sources[name].table
            if table is not None:
                self._refer(node, table, ALL_COLUMNS, access, "whole row", Confidence.LOW)
            return True
        outer = scope.parent
        if owners:
            confidence = Confidence.HIGH if len(owners) == 1 else Confidence.LOW
            resolution = "only table with this column" if len(owners) == 1 else "ambiguous column"
        else:
            owners = [s for s in sources if s.columns is None]
            sole = len(sources) == 1
            while owners and outer is not None:
                # An outer table is known to have it, and an inner one might.
                known = [s for s in outer.sources.values() if name in (s.columns or ())]
                if known:
                    owners, sole = owners + known, False
                    break
                outer = outer.parent
            confidence = Confidence.MEDIUM if sole else Confidence.LOW
            resolution = "only table in the query" if sole else "one of several possible tables"
        for source in owners:
            table = source.table or (source.columns or {}).get(name)
            if table is not None:
                self._refer(node, table, name, access, resolution, confidence)
        return bool(owners)

    # Output

    def _columns(self, table: str) -> _Columns | None:
        known = self.database.tables.get(table)
        return dict.fromkeys(known.columns) if known is not None and known.complete else None

    def _refer(
        self,
        node: exp.Expr,
        table: str,
        column: str | None,
        access: Access,
        resolution: str,
        confidence: Confidence = Confidence.HIGH,
    ) -> None:
        self.result.references.append(
            Reference(
                location=Location(self.path, self._line(node)),
                table=table,
                column=column,
                access=access,
                kind=ReferenceKind.SQL,
                confidence=confidence,
                resolution=resolution,
                symbol=self.symbol,
            )
        )

    def _unresolved(self, node: exp.Expr, reason: str) -> None:
        location = Location(self.path, self._line(node))
        self.result.unresolved.append(Unresolved(location=location, reason=reason))

    def _line(self, node: exp.Expr) -> int:
        named = node.this if isinstance(node, exp.Column) else node
        for candidate in (named, *named.find_all(exp.Identifier, exp.Star)):
            offset = candidate.meta.get("start")
            if offset is not None:
                return self.locate(offset)
        return self.locate(self.start)


def _own_nodes(node: exp.Expr) -> Iterator[exp.Expr]:
    """Everything under ``node`` except the far side of a foreign key."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        if not isinstance(current, exp.Reference):
            stack.extend(current.iter_expressions(reverse=True))


def _constraint_columns(node: exp.Expr) -> list[exp.Expr]:
    found: list[exp.Expr] = []
    for current in _own_nodes(node):
        if isinstance(current, exp.Column):
            found.append(current.this)
        elif isinstance(current, exp.PrimaryKey | exp.ForeignKey):
            found += [e for e in current.expressions if isinstance(e, exp.Identifier)]
        elif isinstance(current, exp.UniqueColumnConstraint):
            listed = current.this.expressions if isinstance(current.this, exp.Schema) else []
            found += [e for e in listed if isinstance(e, exp.Identifier)]
    return found


def _output_name(projection: exp.Expr) -> str | None:
    if isinstance(projection, exp.Alias):
        return identifier_name(projection.args.get("alias"))
    if isinstance(projection, exp.Column):
        return identifier_name(projection.this)
    return projection.output_name.lower() or None
