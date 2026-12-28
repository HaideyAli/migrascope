"""Django migrations to SchemaChange, read as text."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePath

from tree_sitter import Node

from migrascope.core.types import (
    Ignored,
    Location,
    Operation,
    ParsedMigration,
    SchemaChange,
    Scope,
    Unresolved,
)
from migrascope.migrations.python_source import (
    Arguments,
    Constants,
    arguments,
    callee,
    children,
    line,
    parse_python,
    text,
    walk,
)
from migrascope.migrations.sql import parse_sql

# Understood operations that cannot invalidate a table or column reference.
_IGNORED = {
    "AddIndex",
    "AddIndexConcurrently",
    "RemoveIndex",
    "RemoveIndexConcurrently",
    "RenameIndex",
    "AddConstraint",
    "AddConstraintNotValid",
    "ValidateConstraint",
    "RemoveConstraint",
    "AlterConstraint",
    "AlterUniqueTogether",
    "AlterIndexTogether",
    "AlterModelOptions",
    "AlterModelManagers",
    "AlterModelTableComment",
    "CreateExtension",
    "BloomExtension",
    "BtreeGinExtension",
    "BtreeGistExtension",
    "CITextExtension",
    "CryptoExtension",
    "HStoreExtension",
    "TrigramExtension",
    "UnaccentExtension",
}
# South was the migration tool before Django 1.7. Its files use the same directory and class name.
SOUTH = "South"
_SOUTH_BASES = {"SchemaMigration", "DataMigration"}
_AUTO_FIELDS = {"AutoField", "BigAutoField", "SmallAutoField"}
_RELATIONS = {"ForeignKey", "OneToOneField", "ParentalKey"}
_PLAIN_FIELDS = {
    "ArrayField",
    "BigIntegerField",
    "BinaryField",
    "BooleanField",
    "CharField",
    "DateField",
    "DateTimeField",
    "DecimalField",
    "DurationField",
    "EmailField",
    "FileField",
    "FilePathField",
    "FloatField",
    "GeneratedField",
    "GenericIPAddressField",
    "ImageField",
    "IntegerField",
    "JSONField",
    "NullBooleanField",
    "PositiveBigIntegerField",
    "PositiveIntegerField",
    "PositiveSmallIntegerField",
    "SearchVectorField",
    "SlugField",
    "SmallIntegerField",
    "TextField",
    "TimeField",
    "URLField",
    "UUIDField",
}
_MANY_TO_MANY = {"ManyToManyField", "ParentalManyToManyField", "TaggableManager"}

# Reasons that may hide any operation, including a destructive one.
OPAQUE_REASONS = frozenset(
    {
        "syntax error; the rest of the file was still read",
        "Migration class has no operations list",
        "operations are changed by code",
        "operations list is computed",
        "operation is not a direct call",
        "operation class is computed",
        "custom operation class",
        "unknown operation class",
    }
)
_SIZE_ARGUMENTS = ("max_length", "max_digits", "decimal_places")


def parse_django(source: bytes, path: str, *, app_label: str | None = None) -> ParsedMigration:
    """Parse one migration file.

    The app label defaults to the directory above ``migrations/``, which an AppConfig can
    override, so table names built from it are reported as assumed.
    """
    result = ParsedMigration(path)
    root = parse_python(source)
    if root.has_error:
        result.unresolved.append(
            Unresolved(
                location=Location(path, _first_error_line(root)),
                reason="syntax error; the rest of the file was still read",
            )
        )
    migration = _migration_class(root)
    if migration is None:
        result.unresolved.append(
            Unresolved(location=Location(path, 1), reason="no Migration class found")
        )
        return result

    bases = migration.child_by_field_name("superclasses")
    base_names = {text(b).split(".")[-1] for b in children(bases)} if bases is not None else set()
    if base_names & _SOUTH_BASES and "Migration" not in base_names:
        result.unresolved.append(
            Unresolved(
                location=Location(path, line(migration)),
                reason="South migrations are not supported",
                operation=SOUTH,
            )
        )
        return result

    body = migration.child_by_field_name("body")
    assert body is not None
    label = app_label or PurePath(path).parent.parent.name
    local_classes = {text(n) for c in _classes(root) if (n := c.child_by_field_name("name"))}
    reader = _Reader(result, label, Constants(root, body), local_classes)
    reader.read_class(body, line(migration))
    reader.flag_outside_changes(root)
    return result


def _first_error_line(node: Node) -> int:
    if node.type == "ERROR" or node.is_missing:
        return line(node)
    for child in node.children:
        if child.has_error or child.is_missing:
            return _first_error_line(child)
    return line(node)


def _classes(root: Node) -> list[Node]:
    found = []
    for child in children(root):
        definition = child.child_by_field_name("definition") or child
        if definition.type == "class_definition":
            found.append(definition)
    return found


def _migration_class(root: Node) -> Node | None:
    for node in _classes(root):
        name = node.child_by_field_name("name")
        if name is not None and text(name) == "Migration" and node.child_by_field_name("body"):
            return node
    return None


def _mentions_operations(node: Node) -> bool:
    return any(n.type == "identifier" and text(n) == "operations" for n in walk(node))


@dataclass(slots=True)
class _Field:
    column: str | None
    type: str | None = None
    many_to_many: bool = False
    # Set through db_column, so it survives a field rename.
    explicit: bool = False
    # The column name rests on a convention this field class may not follow.
    assumed: bool = False


@dataclass(slots=True)
class _Model:
    """What this file has established about a model so far."""

    table: str | None = None
    # Set through db_table, so it survives a model rename.
    explicit: bool = False
    # Proxy or unmanaged: Django never touches a table for it.
    unmanaged: bool = False
    fields: dict[str, _Field] = field(default_factory=dict)


class _Reader:
    def __init__(
        self, result: ParsedMigration, app: str, constants: Constants, local_classes: set[str]
    ) -> None:
        self.result = result
        self.app = app
        self.constants = constants
        self.local_classes = local_classes
        self.models: dict[str, _Model] = {}
        self.active: set[int] = set()

    # Finding operations

    def read_class(self, body: Node, class_line: int) -> None:
        found = False
        for statement in children(body):
            if statement.type != "expression_statement":
                definition = statement.child_by_field_name("definition") or statement
                nested = definition.type in ("function_definition", "class_definition")
                if not nested and _mentions_operations(statement):
                    found = True
                    self._unresolved(statement, "operations are changed by code")
                continue
            for expression in children(statement):
                left = expression.child_by_field_name("left")
                right = expression.child_by_field_name("right")
                name = text(left) if left is not None else None
                if name == "replaces" and right is not None:
                    empty = right.type in ("list", "tuple") and not children(right)
                    self.result.squashed = not empty
                elif name == "operations" and right is not None:
                    found = True
                    self.read_operations(right, Scope.BOTH)
                elif (left is None or left.type != "identifier") and _mentions_operations(
                    expression
                ):
                    self._unresolved(expression, "operations are changed by code")
        if not found:
            self.result.unresolved.append(
                Unresolved(
                    location=Location(self.result.path, class_line),
                    reason="Migration class has no operations list",
                )
            )

    def flag_outside_changes(self, root: Node) -> None:
        """Report code that reaches the list through the class or an instance."""
        for node in walk(root):
            if node.type != "attribute":
                continue
            owner = node.child_by_field_name("object")
            name = node.child_by_field_name("attribute")
            if owner is None or name is None or text(name) != "operations":
                continue
            if text(owner) in ("Migration", "self", "cls"):
                self._unresolved(node, "operations are changed by code")

    def read_operations(self, node: Node | None, scope: Scope) -> None:
        if node is None or node.type == "none":
            return
        node = self.constants.resolve(node)
        if node.id in self.active:
            self._unresolved(node, "operations list is computed")
            return
        self.active.add(node.id)
        self._read_list(node, scope)
        self.active.discard(node.id)

    def _read_list(self, node: Node, scope: Scope) -> None:
        if node.type in ("list", "tuple"):
            for child in children(node):
                self._read_operation(child, scope)
        elif node.type == "binary_operator" and (op := node.child_by_field_name("operator")):
            if text(op) != "+":
                self._unresolved(node, "operations list is computed")
                return
            self.read_operations(node.child_by_field_name("left"), scope)
            self.read_operations(node.child_by_field_name("right"), scope)
        else:
            self._unresolved(node, "operations list is computed")

    def _read_operation(self, node: Node, scope: Scope) -> None:
        if node.type == "list_splat" and len(children(node)) == 1:
            self.read_operations(children(node)[0], scope)
            return
        node = self.constants.resolve(node)
        if node.type != "call":
            self._unresolved(node, "operation is not a direct call")
            return
        name, bare = callee(node)
        if name is None:
            self._unresolved(node, "operation class is computed")
            return
        handler = _HANDLERS.get(name)
        if bare and name in self.local_classes:
            self._unresolved(node, "custom operation class", name)
        elif handler is not None:
            handler(self, node, arguments(node), scope)
        elif name in _IGNORED:
            args = arguments(node)
            self._ignored(node, name, self._string(args, 0, "model_name"))
        elif name == "RunPython":
            self._unresolved(node, "RunPython executes arbitrary code", name)
        else:
            self._unresolved(node, "unknown operation class", name)

    # Operations

    def _create_model(self, node: Node, args: Arguments, scope: Scope) -> None:
        name = self._string(args, 0, "name")
        if name is None:
            self._dynamic(node, "CreateModel")
            return
        model = _Model()
        fields = args.get(1, "fields")
        fields = self.constants.resolve(fields) if fields is not None else None
        for pair in children(fields) if fields is not None else []:
            parts = children(pair) if pair.type == "tuple" else []
            field_name = self.constants.string(parts[0]) if len(parts) == 2 else None
            if field_name is not None:
                model.fields[field_name.value.lower()] = self._field(field_name.value, parts[1])
        options = args.get(2, "options")
        options = self.constants.resolve(options) if options is not None else None
        model.table = self._default_table(name)
        for pair in children(options) if options is not None else []:
            key = self.constants.string(pair.child_by_field_name("key"))
            value = pair.child_by_field_name("value")
            if key is None or value is None:
                continue
            if key.value == "db_table":
                table = self.constants.string(value)
                model.table = table.value if table else None
                model.explicit = True
            elif key.value in ("proxy", "managed"):
                model.unmanaged |= self.constants.boolean(value) is (key.value == "proxy")
        if scope is not Scope.DATABASE:
            self.models[name.lower()] = model
        self._ignored(node, "CreateModel", name)

    def _delete_model(self, node: Node, args: Arguments, scope: Scope) -> None:
        name = self._string(args, 0, "name")
        if name is None:
            self._dynamic(node, "DeleteModel")
            return
        table, assumed = self._table(name)
        self._change(Operation.DROP_TABLE, node, scope, table=table, model=name, assumed=assumed)
        if scope is not Scope.DATABASE:
            self.models.pop(name.lower(), None)

    def _rename_model(self, node: Node, args: Arguments, scope: Scope) -> None:
        old = self._string(args, 0, "old_name")
        new = self._string(args, 1, "new_name")
        if old is None or new is None:
            self._dynamic(node, "RenameModel")
            return
        known = self.models.get(old.lower())
        table, assumed = self._table(old)
        new_table: str | None = self._default_table(new)
        if known is not None and known.explicit:
            # An explicit db_table survives a model rename.
            new_table = table
            if scope is Scope.BOTH:
                scope = Scope.STATE
        elif "table" in assumed:
            assumed = ("table", "new_table")
        self._change(
            Operation.RENAME_TABLE,
            node,
            scope,
            table=table,
            new_table=new_table,
            model=old,
            new_model=new,
            assumed=assumed,
        )
        if known is not None and scope is not Scope.DATABASE:
            known.table = new_table
            self.models[new.lower()] = self.models.pop(old.lower())

    def _alter_table(self, node: Node, args: Arguments, scope: Scope) -> None:
        name = self._string(args, 0, "name")
        target = args.get(1, "table")
        if name is None or target is None:
            self._dynamic(node, "AlterModelTable")
            return
        if target.type == "none":
            new_table = self._default_table(name)
        else:
            value = self.constants.string(target)
            if value is None:
                self._dynamic(node, "AlterModelTable")
                return
            new_table = value.value
        table, assumed = self._table(name)
        self._change(
            Operation.RENAME_TABLE,
            node,
            scope,
            table=table,
            new_table=new_table,
            model=name,
            assumed=assumed,
        )
        if scope is not Scope.DATABASE:
            model = self.models.setdefault(name.lower(), _Model())
            model.table = new_table
            model.explicit = target.type != "none"

    def _rename_field(self, node: Node, args: Arguments, scope: Scope) -> None:
        model = self._string(args, 0, "model_name")
        old = self._string(args, 1, "old_name")
        new = self._string(args, 2, "new_name")
        if model is None or old is None or new is None:
            self._dynamic(node, "RenameField")
            return
        table, assumed = self._table(model)
        known = self._known_field(model, old)
        if known is None:
            column: str | None = old
            new_column: str | None = new
            assumed += ("column", "new_column")
        elif known.explicit:
            column = new_column = known.column
            if scope is Scope.BOTH:
                scope = Scope.STATE
        elif known.many_to_many:
            column = new_column = None
        else:
            column = known.column
            new_column = f"{new}_id" if known.column == f"{old}_id" else new
        if known is not None and known.assumed:
            assumed += ("column", "new_column")
        self._change(
            Operation.RENAME_COLUMN,
            node,
            scope,
            table=table,
            column=column,
            new_column=new_column,
            model=model,
            field=old,
            new_field=new,
            assumed=assumed,
        )
        if known is not None and scope is not Scope.DATABASE:
            fields = self.models[model.lower()].fields
            fields.pop(old.lower())
            known.column = new_column
            fields[new.lower()] = known

    def _remove_field(self, node: Node, args: Arguments, scope: Scope) -> None:
        model = self._string(args, 0, "model_name")
        name = self._string(args, 1, "name")
        if model is None or name is None:
            self._dynamic(node, "RemoveField")
            return
        table, assumed = self._table(model)
        known = self._known_field(model, name)
        if known is None or known.assumed:
            assumed += ("column",)
        self._change(
            Operation.DROP_COLUMN,
            node,
            scope,
            table=table,
            column=known.column if known is not None else name,
            old_type=known.type if known is not None else None,
            model=model,
            field=name,
            assumed=assumed,
        )
        if known is not None and scope is not Scope.DATABASE:
            self.models[model.lower()].fields.pop(name.lower())

    def _add_field(self, node: Node, args: Arguments, scope: Scope) -> None:
        self._define_field(node, args, scope, "AddField")

    def _alter_field(self, node: Node, args: Arguments, scope: Scope) -> None:
        self._define_field(node, args, scope, "AlterField")

    def _define_field(self, node: Node, args: Arguments, scope: Scope, operation: str) -> None:
        model = self._string(args, 0, "model_name")
        name = self._string(args, 1, "name")
        definition = args.get(2, "field")
        if model is None or name is None or definition is None:
            self._dynamic(node, operation)
            return
        definition = self.constants.resolve(definition)
        if definition.type != "call":
            self._unresolved(node, "field definition is computed", operation)
            return
        previous = self._known_field(model, name)
        new = self._field(name, definition)
        options = arguments(definition)
        table, assumed = self._table(model)
        if new.assumed:
            assumed += ("column",)
        null = options.keyword.get("null")
        nullable = self.constants.boolean(null) is True or new.type == "NullBooleanField"
        unclear = options.has_splat or (null is not None and self.constants.boolean(null) is None)

        def emit(kind: Operation, *, unknown: tuple[str, ...] = ()) -> None:
            self._change(
                kind,
                node,
                scope,
                table=table,
                column=new.column,
                old_type=previous.type if previous is not None else None,
                new_type=new.type,
                model=model,
                field=name,
                assumed=assumed,
                unknown=unknown + (("nullability",) if unclear else ()),
            )

        if scope is not Scope.DATABASE:
            self.models.setdefault(model.lower(), _Model()).fields[name.lower()] = new
        if new.many_to_many:
            # Stored in a join table, so the model's own table gains no column.
            self._ignored(node, operation, model, name)
            return

        if operation == "AddField":
            # Django drops a Python-level default right after backfilling, so an INSERT that
            # omits the column still fails. Only db_default stays in the database.
            filled = (
                "db_default" in options.keyword
                or new.type in _AUTO_FIELDS
                or new.type == "GeneratedField"
            )
            optional = nullable or filled
            emit(Operation.ADD_OPTIONAL_COLUMN if optional else Operation.ADD_REQUIRED_COLUMN)
            return
        if previous is not None and previous.column and previous.column != new.column:
            self._change(
                Operation.RENAME_COLUMN,
                node,
                scope,
                table=table,
                column=previous.column,
                new_column=new.column,
                model=model,
                field=name,
                assumed=assumed,
            )
        # AlterField states only the new definition, so either change may be a no-op.
        if previous is None or previous.type != new.type:
            emit(
                Operation.CHANGE_TYPE,
                unknown=("old_type", "old_column") if previous is None else (),
            )
        if not nullable:
            emit(Operation.SET_NOT_NULL, unknown=("old_nullability",))

    def _run_sql(self, node: Node, args: Arguments, scope: Scope) -> None:
        sql = args.get(0, "sql")
        if sql is None:
            self._dynamic(node, "RunSQL")
        else:
            sql = self.constants.resolve(sql)
            for part in children(sql) if sql.type in ("list", "tuple") else [sql]:
                self._sql_statement(part, scope)
        # Django discards the state half when the whole operation is database-only.
        if scope is not Scope.DATABASE:
            self.read_operations(args.get(2, "state_operations"), Scope.STATE)

    def _sql_statement(self, node: Node, scope: Scope) -> None:
        if scope is Scope.STATE:
            # Django ignores RunSQL inside state_operations.
            self._ignored(node, "RunSQL")
            return
        if node.type == "attribute" and text(node).endswith("RunSQL.noop"):
            self._ignored(node, "RunSQL")
            return
        if node.type in ("tuple", "list") and children(node):
            node = children(node)[0]
        value = self.constants.string(node)
        if value is None:
            self._unresolved(node, "SQL text is computed", "RunSQL")
            return
        parsed = parse_sql(
            value.value,
            self.result.path,
            first_line=value.line,
            single_line=not value.follows_source,
        )
        self.result.changes.extend(parsed.changes)
        self.result.unresolved.extend(parsed.unresolved)
        self.result.ignored.extend(parsed.ignored)

    def _separate(self, node: Node, args: Arguments, scope: Scope) -> None:
        database = args.get(0, "database_operations")
        state = args.get(1, "state_operations")
        if args.has_splat:
            self._dynamic(node, "SeparateDatabaseAndState")
        # Nested inside another split, only the enclosing half takes effect.
        if scope is not Scope.STATE:
            self.read_operations(database, Scope.DATABASE)
        if scope is not Scope.DATABASE:
            self.read_operations(state, Scope.STATE)

    # Helpers

    def _string(self, args: Arguments, position: int, name: str) -> str | None:
        value = self.constants.string(args.get(position, name))
        return value.value if value is not None else None

    def _default_table(self, model: str) -> str:
        return f"{self.app}_{model.lower()}"

    def _table(self, model: str) -> tuple[str | None, tuple[str, ...]]:
        known = self.models.get(model.lower())
        if known is not None and known.table is not None:
            return known.table, () if known.explicit else ("table",)
        return self._default_table(model), ("table",)

    def _known_field(self, model: str, name: str) -> _Field | None:
        known = self.models.get(model.lower())
        return known.fields.get(name.lower()) if known is not None else None

    def _field(self, name: str, node: Node) -> _Field:
        node = self.constants.resolve(node)
        if node.type != "call":
            return _Field(column=name, assumed=True)
        kind, _ = callee(node)
        args = arguments(node)
        if kind in _MANY_TO_MANY:
            return _Field(column=None, type=kind, many_to_many=True)
        # Subclasses such as TreeForeignKey keep the parent's column naming.
        relation = kind in _RELATIONS or (kind or "").endswith(("ForeignKey", "OneToOneField"))
        column = f"{name}_id" if relation else name
        assumed = kind not in _RELATIONS | _PLAIN_FIELDS | _AUTO_FIELDS
        db_column = args.keyword.get("db_column")
        explicit = db_column is not None and db_column.type != "none"
        if explicit:
            value = self.constants.string(db_column)
            column = value.value if value is not None else column
            assumed = value is None
        sizes = [f"{k}={text(args.keyword[k])}" for k in _SIZE_ARGUMENTS if k in args.keyword]
        return _Field(
            column,
            f"{kind}({', '.join(sizes)})" if sizes else kind,
            explicit=explicit,
            assumed=assumed,
        )

    def _location(self, node: Node) -> Location:
        return Location(self.result.path, line(node))

    def _change(
        self,
        operation: Operation,
        node: Node,
        scope: Scope,
        *,
        table: str | None,
        new_table: str | None = None,
        column: str | None = None,
        new_column: str | None = None,
        old_type: str | None = None,
        new_type: str | None = None,
        model: str | None = None,
        new_model: str | None = None,
        field: str | None = None,
        new_field: str | None = None,
        assumed: tuple[str, ...] = (),
        unknown: tuple[str, ...] = (),
    ) -> None:
        known = self.models.get(model.lower()) if model is not None else None
        if known is not None and known.unmanaged and scope is Scope.BOTH:
            scope = Scope.STATE
        self.result.changes.append(
            SchemaChange(
                operation=operation,
                location=self._location(node),
                scope=scope,
                table=table,
                new_table=new_table,
                column=column,
                new_column=new_column,
                old_type=old_type,
                new_type=new_type,
                model=model,
                new_model=new_model,
                field=field,
                new_field=new_field,
                assumed=assumed,
                unknown=unknown,
            )
        )

    def _dynamic(self, node: Node, operation: str) -> None:
        self._unresolved(node, "arguments are missing or computed", operation)

    def _unresolved(self, node: Node, reason: str, operation: str | None = None) -> None:
        self.result.unresolved.append(
            Unresolved(location=self._location(node), reason=reason, operation=operation)
        )

    def _ignored(
        self, node: Node, operation: str, model: str | None = None, field: str | None = None
    ) -> None:
        self.result.ignored.append(
            Ignored(location=self._location(node), operation=operation, model=model, field=field)
        )


_HANDLERS = {
    "CreateModel": _Reader._create_model,
    "DeleteModel": _Reader._delete_model,
    "RenameModel": _Reader._rename_model,
    "AlterModelTable": _Reader._alter_table,
    "RenameField": _Reader._rename_field,
    "RemoveField": _Reader._remove_field,
    "AddField": _Reader._add_field,
    "AlterField": _Reader._alter_field,
    "RunSQL": _Reader._run_sql,
    "SeparateDatabaseAndState": _Reader._separate,
}
