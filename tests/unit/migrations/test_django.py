import textwrap

import pytest

from migrascope.core.types import Operation as Op
from migrascope.core.types import ParsedMigration, SchemaChange, Scope
from migrascope.migrations.django import parse_django

PATH = "src/shop/migrations/0002_x.py"


def parse(operations: str, *, before: str = "", body: str = "") -> ParsedMigration:
    source = (
        "from django.db import migrations, models\n"
        f"{textwrap.dedent(before)}\n"
        "class Migration(migrations.Migration):\n"
        f"{textwrap.indent(textwrap.dedent(body), '    ')}\n"
        f"    operations = [{operations}]\n"
    )
    return parse_django(source.encode(), PATH)


def only(operations: str, **context: str) -> SchemaChange:
    result = parse(operations, **context)
    assert not result.unresolved
    assert len(result.changes) == 1
    return result.changes[0]


CREATE = (
    "migrations.CreateModel(name='Order', fields=["
    "('id', models.AutoField(primary_key=True)),"
    "('email', models.EmailField(db_column='mail')),"
    "('buyer', models.ForeignKey('shop.Customer', models.CASCADE)),"
    "('tags', models.ManyToManyField('shop.Tag'))], options={OPTIONS}),"
)
PLAIN = CREATE.replace("OPTIONS", "")
NAMED = CREATE.replace("OPTIONS", "'db_table': 'orders'")


@pytest.mark.parametrize(
    "operation",
    [
        "migrations.RenameField('customer', 'email', 'mail')",
        "migrations.RenameField(model_name='customer', old_name='email', new_name='mail')",
        "RenameField('customer', new_name='mail', old_name='email')",
        "m.RenameField(model_name='customer', old_name='em' 'ail', new_name=u'mail',)",
    ],
)
def test_rename_field_call_styles(operation: str) -> None:
    change = only(operation)
    assert change.operation is Op.RENAME_COLUMN
    assert change.scope is Scope.BOTH
    assert (change.model, change.field, change.new_field) == ("customer", "email", "mail")
    assert (change.table, change.column, change.new_column) == ("shop_customer", "email", "mail")
    assert change.assumed == ("table", "column", "new_column")


def test_remove_field_marks_names_as_assumed() -> None:
    change = only("migrations.RemoveField(model_name='customer', name='email')")
    assert (change.operation, change.column) == (Op.DROP_COLUMN, "email")
    assert change.assumed == ("table", "column")


def test_delete_model() -> None:
    change = only("migrations.DeleteModel('Customer')")
    assert (change.operation, change.table) == (Op.DROP_TABLE, "shop_customer")


def test_rename_model() -> None:
    change = only("migrations.RenameModel('Customer', 'Buyer')")
    assert (change.operation, change.table, change.new_table) == (
        Op.RENAME_TABLE,
        "shop_customer",
        "shop_buyer",
    )
    assert change.assumed == ("table", "new_table")


def test_rename_model_with_db_table_leaves_database_alone() -> None:
    change = only(NAMED + "migrations.RenameModel('Order', 'Sale')")
    assert change.scope is Scope.STATE
    assert (change.table, change.new_table) == ("orders", "orders")


def test_rename_model_carries_known_table_forward() -> None:
    result = parse(
        NAMED + "migrations.RenameModel('Order', 'Sale'), migrations.DeleteModel('Sale')"
    )
    assert result.changes[1].table == "orders"


@pytest.mark.parametrize(
    ("table", "expected"), [("'clients'", "clients"), ("None", "shop_customer")]
)
def test_alter_model_table(table: str, expected: str) -> None:
    change = only(f"migrations.AlterModelTable('customer', {table})")
    assert (change.operation, change.new_table) == (Op.RENAME_TABLE, expected)


def test_db_table_from_same_file_is_not_assumed() -> None:
    change = only(NAMED + "migrations.RemoveField('order', 'email')")
    assert (change.table, change.column, change.assumed) == ("orders", "mail", ())


def test_rename_field_with_db_column_leaves_database_alone() -> None:
    change = only(PLAIN + "migrations.RenameField('order', 'email', 'contact')")
    assert change.scope is Scope.STATE
    assert (change.column, change.new_column) == ("mail", "mail")


def test_known_foreign_key_uses_id_column() -> None:
    change = only(PLAIN + "migrations.RenameField('order', 'buyer', 'client')")
    assert (change.column, change.new_column) == ("buyer_id", "client_id")


@pytest.mark.parametrize(
    ("definition", "operation"),
    [
        ("models.TextField(null=True)", Op.ADD_OPTIONAL_COLUMN),
        ("models.TextField(db_default='')", Op.ADD_OPTIONAL_COLUMN),
        ("models.BigAutoField(primary_key=True)", Op.ADD_OPTIONAL_COLUMN),
        ("models.TextField()", Op.ADD_REQUIRED_COLUMN),
        ("models.TextField(null=False)", Op.ADD_REQUIRED_COLUMN),
        ("models.TextField(default='')", Op.ADD_REQUIRED_COLUMN),
    ],
)
def test_add_field(definition: str, operation: Op) -> None:
    assert only(f"migrations.AddField('customer', 'note', {definition})").operation is operation


@pytest.mark.parametrize(
    ("definition", "column", "type_name"),
    [
        ("models.CharField(max_length=20, null=True)", "x", "CharField(max_length=20)"),
        ("models.ForeignKey('a.B', models.CASCADE, null=True)", "x_id", "ForeignKey"),
        ("models.IntegerField(db_column='y', null=True)", "y", "IntegerField"),
    ],
)
def test_add_field_column_and_type(definition: str, column: str, type_name: str) -> None:
    change = only(f"migrations.AddField('customer', 'x', {definition})")
    assert (change.column, change.new_type) == (column, type_name)


def test_add_many_to_many_adds_no_column() -> None:
    result = parse("migrations.AddField('customer', 'tags', models.ManyToManyField('shop.Tag'))")
    assert result.changes == []
    assert [i.operation for i in result.ignored] == ["AddField"]


def test_alter_field_reports_what_it_cannot_know() -> None:
    result = parse("migrations.AlterField('customer', 'age', models.BigIntegerField())")
    assert [(c.operation, c.unknown) for c in result.changes] == [
        (Op.CHANGE_TYPE, ("old_type", "old_column")),
        (Op.SET_NOT_NULL, ("old_nullability",)),
    ]


def test_alter_field_with_known_type() -> None:
    result = parse(
        "migrations.AddField('customer', 'age', models.IntegerField(null=True)),"
        "migrations.AlterField('customer', 'age', models.BigIntegerField(null=True))"
    )
    change = result.changes[1]
    assert (change.operation, change.old_type, change.new_type, change.unknown) == (
        Op.CHANGE_TYPE,
        "IntegerField",
        "BigIntegerField",
        (),
    )


def test_run_sql_reports_lines_in_the_python_file() -> None:
    result = parse('migrations.RunSQL("""\nALTER TABLE t\n  DROP COLUMN a;\n""", reverse_sql="")')
    change = result.changes[0]
    assert (change.operation, change.scope) == (Op.DROP_COLUMN, Scope.DATABASE)
    assert change.location.line == 7


@pytest.mark.parametrize(
    "operation",
    [
        "migrations.RunSQL('DROP TABLE t')",
        "migrations.RunSQL(sql='DROP ' 'TABLE t')",
        "migrations.RunSQL('DROP ' + 'TABLE t')",
        "migrations.RunSQL(['DROP TABLE t'])",
        "migrations.RunSQL([('DROP TABLE t', None)])",
        "migrations.RunSQL(DROP)",
    ],
)
def test_run_sql_string_forms(operation: str) -> None:
    change = only(operation, before="DROP = 'DROP TABLE t'")
    assert (change.operation, change.table) == (Op.DROP_TABLE, "t")


@pytest.mark.parametrize(
    "operation",
    [
        "migrations.RunSQL(f'DROP TABLE {name}')",
        "migrations.RunSQL('DROP TABLE %s' % name)",
        "migrations.RunSQL(TWICE)",
        "migrations.RunPython(forwards)",
        "SafeRemoveField('customer', 'email')",
        "migrations.RemoveField('customer', name)",
        "migrations.RemoveField(**options)",
        "make_operation()",
        "LocalOperation()",
        "migrations.AddField('customer', 'x', make_field)",
    ],
)
def test_dynamic_operation_is_unresolved(operation: str) -> None:
    result = parse(
        operation,
        before="""
        TWICE = 'DROP TABLE a'
        TWICE = 'DROP TABLE b'
        class LocalOperation(migrations.RemoveField): pass
        """,
    )
    assert result.changes == []
    assert len(result.unresolved) == 1


def test_run_sql_noop_is_ignored() -> None:
    result = parse("migrations.RunSQL(migrations.RunSQL.noop, 'DROP TABLE t')")
    assert (result.changes, result.unresolved) == ([], [])


def test_run_sql_state_operations() -> None:
    result = parse(
        "migrations.RunSQL('ALTER TABLE t DROP COLUMN a',"
        " state_operations=[migrations.RemoveField('t', 'a')])"
    )
    assert [c.scope for c in result.changes] == [Scope.DATABASE, Scope.STATE]


@pytest.mark.parametrize(
    "arguments",
    [
        "database_operations=[migrations.DeleteModel('A')],"
        " state_operations=[migrations.DeleteModel('B')]",
        "[migrations.DeleteModel('A')], [migrations.DeleteModel('B')]",
    ],
)
def test_separate_database_and_state_keeps_halves_apart(arguments: str) -> None:
    result = parse(f"migrations.SeparateDatabaseAndState({arguments})")
    assert [(c.model, c.scope) for c in result.changes] == [
        ("A", Scope.DATABASE),
        ("B", Scope.STATE),
    ]


def test_operations_through_names_splats_and_addition() -> None:
    source = b"""
FIRST = [migrations.DeleteModel("A")]
class Migration(migrations.Migration):
    state = [migrations.DeleteModel("B")]
    operations = FIRST + [*state, migrations.DeleteModel("C")]
"""
    assert [c.model for c in parse_django(source, PATH).changes] == ["A", "B", "C"]


def test_computed_operations_list_is_unresolved() -> None:
    source = b"class Migration(migrations.Migration):\n    operations = build()\n"
    assert parse_django(source, PATH).unresolved[0].reason == "operations list is computed"


def test_conditional_operations_are_unresolved() -> None:
    source = b"""
class Migration(migrations.Migration):
    operations = []
    if settings.X:
        operations += [migrations.DeleteModel("A")]
"""
    assert len(parse_django(source, PATH).unresolved) == 1


def test_missing_migration_class_is_unresolved() -> None:
    assert len(parse_django(b"x = 1\n", PATH).unresolved) == 1


def test_syntax_error_is_reported_and_the_rest_still_read() -> None:
    source = b"""print 'python 2'
class Migration(migrations.Migration):
    operations = [migrations.DeleteModel("A")]
"""
    broken = source + b"\ndef broken(:\n"
    result = parse_django(broken, PATH)
    assert [c.model for c in result.changes] == ["A"]
    assert "syntax error" in result.unresolved[0].reason


def test_south_migration_is_unresolved() -> None:
    source = b"class Migration(SchemaMigration):\n    def forwards(self, orm): pass\n"
    result = parse_django(source, PATH)
    assert [u.operation for u in result.unresolved] == ["South"]


def test_squashed_migration_is_flagged() -> None:
    body = "replaces = [('shop', '0001_initial')]"
    assert parse("", body=body).squashed
    assert not parse("").squashed


def test_app_label_can_be_overridden() -> None:
    source = b"class Migration(M):\n    operations = [migrations.DeleteModel('A')]\n"
    assert parse_django(source, PATH, app_label="store").changes[0].table == "store_a"


def test_harmless_operations_are_listed_as_ignored() -> None:
    result = parse("migrations.AlterModelOptions(name='customer', options={})")
    assert (result.changes, result.unresolved) == ([], [])
    assert [i.operation for i in result.ignored] == ["AlterModelOptions"]


@pytest.mark.parametrize(
    "source",
    [
        "from .base import OPS\nOPS = OPS + [{DELETE}]\n{CLASS} OPS\n",
        "{CLASS} []\n    operations = operations + [{DELETE}]\n",
        "A = B + [{DELETE}]\nB = A + []\n{CLASS} A\n",
    ],
)
def test_self_referencing_operations_do_not_recurse(source: str) -> None:
    result = parse_source(source)
    assert result.unresolved


def test_self_referencing_string_does_not_recurse() -> None:
    result = parse_source("A = B + B\nB = A + A\n{CLASS} [migrations.RunSQL(A)]\n")
    assert [u.reason for u in result.unresolved] == ["SQL text is computed"]


@pytest.mark.parametrize(
    "source",
    [
        "{CLASS} []\nMigration.operations.append({DELETE})\n",
        "{CLASS} []\nMigration.operations += [{DELETE}]\n",
        "OPS = []\nOPS.append({DELETE})\n{CLASS} OPS\n",
        "OPS = []\nfor m in 'ab':\n    OPS.append({DELETE})\n{CLASS} OPS\n",
        "OPS = []\ndef add():\n    OPS.append({DELETE})\nadd()\n{CLASS} OPS\n",
        "OPS = [None]\nOPS[0] = {DELETE}\n{CLASS} OPS\n",
        "{CLASS} []\n    def __init__(self):\n        self.operations = [{DELETE}]\n",
        "{CLASS} []\n    while X:\n        operations.append({DELETE})\n",
        "{CLASS} []\n    operations.append({DELETE})\n",
    ],
)
def test_operations_changed_by_code_are_unresolved(source: str) -> None:
    assert len(parse_source(source).unresolved) == 1


def test_conditionally_reassigned_constant_is_not_trusted() -> None:
    result = parse_source(
        "T = 'DROP TABLE a'\nif X:\n    T = 'DROP TABLE b'\n{CLASS} [migrations.RunSQL(T)]\n"
    )
    assert result.changes == []
    assert len(result.unresolved) == 1


def test_same_name_inside_a_function_does_not_hide_a_constant() -> None:
    source = "T = 'DROP TABLE a'\ndef f():\n    T = 1\n{CLASS} [migrations.RunSQL(T)]\n"
    assert [c.table for c in parse_source(source).changes] == ["a"]


def parse_source(template: str) -> ParsedMigration:
    source = template.replace("{DELETE}", "migrations.DeleteModel('A')").replace(
        "{CLASS}", "class Migration(migrations.Migration):\n    operations ="
    )
    return parse_django(source.encode(), PATH)


def test_field_rename_that_keeps_its_column() -> None:
    result = parse(
        "migrations.AlterField('c', 'email', models.EmailField(db_column='email')),"
        "migrations.RenameField('c', 'email', 'contact')"
    )
    rename = result.changes[-1]
    assert (rename.scope, rename.column, rename.new_column) == (Scope.STATE, "email", "email")


def test_model_rename_that_keeps_its_table() -> None:
    result = parse(
        "migrations.AlterModelTable('order', 'shop_order'),migrations.RenameModel('Order', 'Sale')"
    )
    rename = result.changes[-1]
    assert (rename.scope, rename.new_table) == (Scope.STATE, "shop_order")


def test_alter_field_can_rename_the_column() -> None:
    result = parse(
        "migrations.AddField('c', 'x', models.TextField(null=True)),"
        "migrations.AlterField('c', 'x', models.TextField(null=True, db_column='y'))"
    )
    change = result.changes[-1]
    assert (change.operation, change.column, change.new_column) == (Op.RENAME_COLUMN, "x", "y")


@pytest.mark.parametrize(
    ("definition", "operation", "column", "assumed", "unknown"),
    [
        ("models.TextField(null=YES)", Op.ADD_OPTIONAL_COLUMN, "x", (), ()),
        ("models.NullBooleanField()", Op.ADD_OPTIONAL_COLUMN, "x", (), ()),
        ("models.TextField(null=S.N)", Op.ADD_REQUIRED_COLUMN, "x", (), ("nullability",)),
        ("TreeForeignKey('c', null=True)", Op.ADD_OPTIONAL_COLUMN, "x_id", ("column",), ()),
        ("MoneyField(null=True)", Op.ADD_OPTIONAL_COLUMN, "x", ("column",), ()),
        ("models.TextField(db_column=C, null=YES)", Op.ADD_OPTIONAL_COLUMN, "x", ("column",), ()),
    ],
)
def test_uncertain_field_details_are_marked(
    definition: str,
    operation: Op,
    column: str,
    assumed: tuple[str, ...],
    unknown: tuple[str, ...],
) -> None:
    change = only(f"migrations.AddField('c', 'x', {definition})", before="YES = True")
    assert (change.operation, change.column) == (operation, column)
    assert (change.assumed, change.unknown) == (("table", *assumed), unknown)


@pytest.mark.parametrize("option", ["'proxy': True", "'managed': False"])
def test_deleting_a_model_without_a_table_leaves_the_database_alone(option: str) -> None:
    create = CREATE.replace("OPTIONS", option)
    assert only(create + "migrations.DeleteModel('Order')").scope is Scope.STATE


def test_managed_model_still_drops_its_table() -> None:
    create = CREATE.replace("OPTIONS", "'managed': True")
    assert only(create + "migrations.DeleteModel('Order')").scope is Scope.BOTH


def test_state_half_of_database_only_sql_is_discarded() -> None:
    result = parse(
        "migrations.SeparateDatabaseAndState(database_operations=[migrations.RunSQL("
        "'DROP TABLE a', state_operations=[migrations.DeleteModel('A')])])"
    )
    assert [(c.table, c.scope) for c in result.changes] == [("a", Scope.DATABASE)]


def test_mixin_that_shares_a_south_name_is_still_read() -> None:
    source = b"class Migration(DataMigration, migrations.Migration):\n"
    source += b"    operations = [migrations.DeleteModel('A')]\n"
    assert len(parse_django(source, PATH).changes) == 1


@pytest.mark.parametrize("empty", ["[]", "()"])
def test_empty_replaces_is_not_squashed(empty: str) -> None:
    assert not parse("", body=f"replaces = {empty}").squashed


def test_warnings_do_not_quote_the_source(recwarn: pytest.WarningsRecorder) -> None:
    parse(r"migrations.RunSQL('SELECT \S')")
    assert len(recwarn) == 0
