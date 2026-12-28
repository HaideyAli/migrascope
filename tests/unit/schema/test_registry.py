import pytest

from migrascope.core.types import Operation, Scope
from migrascope.schema.registry import Registry


def django(*operations: str, after: str = "", extra: str = "") -> bytes:
    body = ", ".join(f"migrations.{o}" for o in operations)
    return (
        f"class Migration(migrations.Migration):\n    {extra or 'pass'}\n"
        f"    dependencies = [{after}]\n    operations = [{body}]\n"
    ).encode()


def tables(registry: Registry, version: str | None = None) -> dict[str, list[str]]:
    database = registry.snapshot(version).database
    return {name: sorted(table.columns) for name, table in sorted(database.tables.items())}


INITIAL = django(
    "CreateModel('Customer', fields=[('id', models.AutoField(primary_key=True)),"
    " ('email', models.EmailField()), ('team', models.ForeignKey('shop.Team', models.CASCADE))])"
)
P = "shop/migrations/"


def history() -> Registry:
    return Registry(
        {
            f"{P}0001_initial.py": INITIAL,
            f"{P}0002_a.py": django(
                "RenameField('customer', 'email', 'mail')",
                "AddField('customer', 'note', models.TextField(null=True))",
                after="('shop', '0001_initial')",
            ),
            f"{P}0003_b.py": django(
                "RemoveField('customer', 'team')",
                "RenameModel('Customer', 'Buyer')",
                after="('shop', '0002_a')",
            ),
            f"{P}0004_c.py": django("DeleteModel('Buyer')", after="('shop', '0003_b')"),
        }
    )


def test_snapshots_through_renames_and_drops() -> None:
    registry = history()
    assert tables(registry, f"{P}0001_initial.py") == {"shop_customer": ["email", "id", "team_id"]}
    assert tables(registry, f"{P}0002_a.py") == {"shop_customer": ["id", "mail", "note", "team_id"]}
    assert tables(registry, f"{P}0003_b.py") == {"shop_buyer": ["id", "mail", "note"]}
    assert tables(registry) == {}
    assert registry.problems == []


def test_state_settles_what_one_file_cannot_show() -> None:
    registry = history()
    state = registry.snapshot(f"{P}0002_a.py")
    source = django(
        "RemoveField('customer', 'team')",
        "AlterField('customer', 'mail', models.EmailField())",
        "AlterField('customer', 'note', models.TextField())",
    )
    changes = registry.parse(source, f"{P}0003_new.py", state).changes
    assert [(c.operation, c.table, c.column, c.assumed, c.unknown) for c in changes] == [
        (Operation.DROP_COLUMN, "shop_customer", "team_id", (), ()),
        (Operation.SET_NOT_NULL, "shop_customer", "note", (), ()),
    ]


def test_snapshot_is_a_copy() -> None:
    registry = history()
    registry.snapshot().models.clear()
    registry.snapshot(f"{P}0001_initial.py").database.tables.clear()
    assert tables(registry, f"{P}0001_initial.py")


def test_order_follows_dependencies_across_apps() -> None:
    registry = Registry(
        {
            "a/migrations/0001_x.py": django(after="('b', '0002_y')"),
            "b/migrations/0001_x.py": django(),
            "b/migrations/0002_y.py": django(after="('b', '__first__')"),
            "c/migrations/0001_x.py": django(extra="run_before = [('b', '0001_x')]"),
        }
    )
    assert registry.versions == [
        "c/migrations/0001_x.py",
        "b/migrations/0001_x.py",
        "b/migrations/0002_y.py",
        "a/migrations/0001_x.py",
    ]


def test_squashed_migration_stands_in_for_what_it_replaces() -> None:
    squash = django(
        "CreateModel('A', fields=[('id', models.AutoField())])",
        extra="replaces = [('shop', '0001_a'), ('shop', '0002_b')]",
    )
    registry = Registry(
        {
            f"{P}0001_a.py": django("CreateModel('Old', fields=[])"),
            f"{P}0002_b.py": django(after="('shop', '0001_a')"),
            f"{P}0001_squashed_0002.py": squash,
            f"{P}0003_c.py": django(after="('shop', '0002_b')"),
        }
    )
    assert registry.versions == [f"{P}0001_squashed_0002.py", f"{P}0003_c.py"]
    assert list(tables(registry)) == ["shop_a"]


def test_problems_are_reported() -> None:
    missing = Registry({f"{P}0002_b.py": django(after="('shop', '0001_gone')")})
    assert len(missing.problems) == 1
    cycle = Registry(
        {
            f"{P}0001_a.py": django(after="('shop', '0002_b')"),
            f"{P}0002_b.py": django(after="('shop', '0001_a')"),
        }
    )
    assert len(cycle.problems) == 2
    assert len(cycle.versions) == 2


def test_app_label_comes_from_apps_py() -> None:
    config = b"class ShopConfig(AppConfig):\n    name = 'x.shop'\n    label = 'store'\n"
    registry = Registry({"x/shop/apps.py": config, "x/shop/migrations/0001_initial.py": INITIAL})
    assert list(tables(registry)) == ["store_customer"]


def test_split_operations_let_models_and_database_differ() -> None:
    split = (
        "SeparateDatabaseAndState(state_operations=[migrations.RemoveField('customer', 'email')])"
    )
    registry = Registry(
        {
            f"{P}0001_initial.py": INITIAL,
            f"{P}0002_split.py": django(split, after="('shop', '0001_initial')"),
        }
    )
    state = registry.snapshot()
    assert "email" not in state.models["shop", "customer"].fields
    assert "email" in state.database.tables["shop_customer"].columns


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        ("RenameField('post', 'tags', 'labels')", "blog_post_labels"),
        ("AlterModelTable('post', 'posts')", "posts_tags"),
        ("RemoveField('post', 'tags')", None),
    ],
)
def test_join_tables(operation: str, expected: str | None) -> None:
    create = "CreateModel('Post', fields=[('tags', models.ManyToManyField('blog.Tag'))])"
    registry = Registry({"blog/migrations/0001_a.py": django(create, operation)})
    joins = {t: c for t, c in tables(registry).items() if c}
    assert joins == ({expected: ["id", "post_id", "tag_id"]} if expected else {})


def test_sql_migrations_run_in_number_order() -> None:
    registry = Registry(
        {
            "db/migrations/10_drop.sql": b"ALTER TABLE t DROP COLUMN b;",
            "db/migrations/9_create.sql": b"CREATE TABLE t (a int NOT NULL, b text, c int);",
            "db/migrations/9_create.down.sql": b"DROP TABLE t;",
        }
    )
    assert tables(registry) == {"t": ["a", "c"]}
    column = registry.snapshot().database.tables["t"].columns["a"]
    assert (column.type, column.nullable) == ("INT", False)


def test_raw_sql_inside_django_updates_the_database() -> None:
    registry = Registry(
        {f"{P}0001_a.py": django("RunSQL('CREATE TABLE raw (a int); ALTER TABLE raw ADD b int')")}
    )
    assert tables(registry) == {"raw": ["a", "b"]}


def test_new_change_reports_database_scope_for_raw_sql() -> None:
    registry = history()
    state = registry.snapshot(f"{P}0001_initial.py")
    source = django("RunSQL('ALTER TABLE shop_customer ALTER COLUMN email TYPE text')")
    [change] = registry.parse(source, f"{P}0002_x.py", state).changes
    assert (change.scope, change.old_type, change.new_type) == (
        Scope.DATABASE,
        "EmailField",
        "TEXT",
    )


def blog(*operations: str) -> Registry:
    return Registry({"blog/migrations/0001_a.py": django(*operations)})


def test_renaming_a_model_renames_the_columns_that_point_at_it() -> None:
    registry = blog(
        "CreateModel('Tag', fields=[('id', models.AutoField(primary_key=True))])",
        "CreateModel('Post', fields=[('tags', models.ManyToManyField('blog.Tag')),"
        " ('related', models.ManyToManyField('self'))])",
        "RenameModel('Post', 'Entry')",
        "RenameModel('Tag', 'Label')",
    )
    found = tables(registry)
    assert found["blog_entry_tags"] == ["entry_id", "id", "label_id"]
    assert found["blog_entry_related"] == ["from_entry_id", "id", "to_entry_id"]


def test_join_table_keeps_an_explicit_name() -> None:
    field = "('tags', models.ManyToManyField('blog.Tag', db_table='post_tag'))"
    assert "post_tag" in tables(blog(f"CreateModel('Post', fields=[{field}])"))


def test_deleting_a_model_deletes_its_join_tables() -> None:
    field = "('tags', models.ManyToManyField('blog.Tag'))"
    registry = blog(f"CreateModel('Post', fields=[{field}])", "DeleteModel('Post')")
    assert tables(registry) == {}


def test_loosened_columns_become_nullable() -> None:
    registry = blog(
        "CreateModel('Post', fields=[('title', models.TextField())])",
        "AlterField('post', 'title', models.TextField(null=True))",
    )
    assert registry.snapshot().database.tables["blog_post"].columns["title"].nullable is True
    sql = b"CREATE TABLE t (a int NOT NULL); ALTER TABLE t ALTER COLUMN a DROP NOT NULL;"
    registry = Registry({"db/migrations/1_a.sql": sql})
    assert registry.snapshot().database.tables["t"].columns["a"].nullable is True


def test_serial_columns_are_required() -> None:
    sql = b"CREATE TABLE t (a serial, b int GENERATED ALWAYS AS IDENTITY, c int);"
    columns = Registry({"db/migrations/1_a.sql": sql}).snapshot().database.tables["t"].columns
    assert [columns[c].nullable for c in "abc"] == [False, False, True]


def test_adding_an_existing_column_changes_nothing() -> None:
    sql = b"CREATE TABLE t (a int NOT NULL); ALTER TABLE t ADD COLUMN IF NOT EXISTS a text;"
    column = Registry({"db/migrations/1_a.sql": sql}).snapshot().database.tables["t"].columns["a"]
    assert (column.type, column.nullable) == ("INT", False)


@pytest.mark.parametrize("marker", ["-- +goose Down", "-- migrate:down", "-- +migrate Down"])
def test_undo_section_is_not_applied(marker: str) -> None:
    sql = f"CREATE TABLE t (a int);\n{marker}\nDROP TABLE t;\n".encode()
    assert tables(Registry({"db/migrations/1_a.sql": sql})) == {"t": ["a"]}


def test_database_half_sees_its_own_earlier_operations() -> None:
    registry = blog(
        "CreateModel('Post', fields=[('title', models.TextField())])",
        "SeparateDatabaseAndState(database_operations=["
        "migrations.RenameField('post', 'title', 'name'),"
        " migrations.RenameField('post', 'name', 'label')])",
    )
    assert tables(registry)["blog_post"] == ["label"]
    assert "title" in registry.snapshot().models["blog", "post"].fields


def test_swappable_dependency_orders_the_user_app_first() -> None:
    user = "CreateModel('User', fields=[('id', models.AutoField(primary_key=True))])"
    registry = Registry(
        {
            "proj/settings.py": b"AUTH_USER_MODEL = 'users.User'\n",
            "a/migrations/0001_a.py": django(
                after="migrations.swappable_dependency(settings.AUTH_USER_MODEL)"
            ),
            "users/migrations/0001_a.py": django(user),
        }
    )
    assert registry.versions == ["users/migrations/0001_a.py", "a/migrations/0001_a.py"]


def test_computed_dependencies_are_reported() -> None:
    source = (
        b"class Migration(migrations.Migration):\n    dependencies = find()\n    operations = []\n"
    )
    assert Registry({"a/migrations/0001_a.py": source}).problems
