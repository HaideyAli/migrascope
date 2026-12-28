"""Reading a Django field definition, in a migration or a model class."""

from __future__ import annotations

from tree_sitter import Node

from migrascope.migrations.python_source import Arguments, Constants, arguments, callee, text
from migrascope.schema.state import Field

AUTO_FIELDS = {"AutoField", "BigAutoField", "SmallAutoField"}
RELATIONS = {"ForeignKey", "OneToOneField", "ParentalKey"}
PLAIN_FIELDS = {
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
MANY_TO_MANY = {"ManyToManyField", "ParentalManyToManyField", "TaggableManager"}
_SIZE_ARGUMENTS = ("max_length", "max_digits", "decimal_places")


def read_field(name: str, node: Node, constants: Constants) -> Field:
    """A field definition such as ``models.CharField(max_length=20)``."""
    node = constants.resolve(node)
    if node.type != "call":
        return Field(column=name, assumed=True)
    kind, _ = callee(node)
    args = arguments(node)
    related = constants.string(args.keyword.get("related_name"))
    if kind in MANY_TO_MANY:
        through = args.keyword.get("through")
        named = constants.string(args.keyword.get("db_table"))
        default = f"{{table}}_{name}"
        return Field(
            column=None,
            type=kind,
            many_to_many=True,
            target=_target(args, constants),
            related_name=related.value if related is not None else None,
            join_table=(named.value if named else default) if through is None else None,
        )
    # Subclasses such as TreeForeignKey keep the parent's column naming.
    relation = kind in RELATIONS or (kind or "").endswith(("ForeignKey", "OneToOneField"))
    column = f"{name}_id" if relation else name
    assumed = kind not in RELATIONS | PLAIN_FIELDS | AUTO_FIELDS
    db_column = args.keyword.get("db_column")
    explicit = db_column is not None and db_column.type != "none"
    if explicit:
        value = constants.string(db_column)
        column = value.value if value is not None else column
        assumed = value is None
    sizes = [f"{k}={text(args.keyword[k])}" for k in _SIZE_ARGUMENTS if k in args.keyword]
    return Field(
        column,
        f"{kind}({', '.join(sizes)})" if sizes else kind,
        nullable=_nullable(kind, args, constants),
        explicit=explicit,
        assumed=assumed,
        target=_target(args, constants) if relation else None,
        related_name=related.value if related is not None else None,
        filled="db_default" in args.keyword or kind in AUTO_FIELDS or kind == "GeneratedField",
    )


def _nullable(kind: str | None, args: Arguments, constants: Constants) -> bool | None:
    null = args.keyword.get("null")
    if kind == "NullBooleanField":
        return True
    if null is None:
        return None if args.has_splat else False
    return constants.boolean(null)


def _target(args: Arguments, constants: Constants) -> str | None:
    node = args.get(0, "to")
    if node is None:
        return None
    value = constants.string(node)
    return value.value if value is not None else text(node)
