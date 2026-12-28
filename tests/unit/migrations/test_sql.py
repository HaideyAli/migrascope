import pytest

from migrascope.core.types import Operation as Op
from migrascope.core.types import ParsedMigration, SchemaChange, Scope
from migrascope.migrations.sql import parse_sql


def parse(sql: str) -> ParsedMigration:
    return parse_sql(sql, "m.sql")


def only(sql: str) -> SchemaChange:
    result = parse(sql)
    assert not result.unresolved
    assert len(result.changes) == 1
    return result.changes[0]


@pytest.mark.parametrize(
    ("sql", "operation", "expected"),
    [
        (
            "ALTER TABLE t RENAME COLUMN a TO b",
            Op.RENAME_COLUMN,
            {"table": "t", "column": "a", "new_column": "b"},
        ),
        ("ALTER TABLE t RENAME a TO b", Op.RENAME_COLUMN, {"column": "a", "new_column": "b"}),
        ("ALTER TABLE t DROP COLUMN a", Op.DROP_COLUMN, {"table": "t", "column": "a"}),
        ("ALTER TABLE ONLY t DROP a CASCADE", Op.DROP_COLUMN, {"table": "t", "column": "a"}),
        ("ALTER TABLE IF EXISTS t DROP COLUMN IF EXISTS a", Op.DROP_COLUMN, {"column": "a"}),
        ("ALTER TABLE t RENAME TO u", Op.RENAME_TABLE, {"table": "t", "new_table": "u"}),
        ("DROP TABLE t", Op.DROP_TABLE, {"table": "t", "column": None}),
        ("DROP TABLE IF EXISTS s.t CASCADE", Op.DROP_TABLE, {"schema": "s", "table": "t"}),
        (
            "ALTER TABLE t ALTER COLUMN a TYPE text USING b::text",
            Op.CHANGE_TYPE,
            {"column": "a", "new_type": "TEXT", "unknown": ("old_type",)},
        ),
        ("ALTER TABLE t ALTER a SET DATA TYPE bigint", Op.CHANGE_TYPE, {"new_type": "BIGINT"}),
        ("ALTER TABLE t ALTER COLUMN a SET NOT NULL", Op.SET_NOT_NULL, {"column": "a"}),
    ],
)
def test_single_change(sql: str, operation: Op, expected: dict[str, object]) -> None:
    change = only(sql)
    assert change.operation is operation
    assert change.scope is Scope.DATABASE
    assert {key: getattr(change, key) for key in expected} == expected


@pytest.mark.parametrize(
    ("definition", "operation"),
    [
        ("int", Op.ADD_OPTIONAL_COLUMN),
        ("int NULL", Op.ADD_OPTIONAL_COLUMN),
        ("int DEFAULT 1", Op.ADD_OPTIONAL_COLUMN),
        ("int NOT NULL DEFAULT 1", Op.ADD_OPTIONAL_COLUMN),
        ("serial NOT NULL", Op.ADD_OPTIONAL_COLUMN),
        ("bigserial PRIMARY KEY", Op.ADD_OPTIONAL_COLUMN),
        ("int GENERATED ALWAYS AS IDENTITY NOT NULL", Op.ADD_OPTIONAL_COLUMN),
        ("int NOT NULL", Op.ADD_REQUIRED_COLUMN),
        ("serial8 NOT NULL", Op.ADD_OPTIONAL_COLUMN),
        ("serial4 NOT NULL", Op.ADD_OPTIONAL_COLUMN),
        ("int NOT NULL DEFAULT NULL::int", Op.ADD_REQUIRED_COLUMN),
        ("int PRIMARY KEY", Op.ADD_REQUIRED_COLUMN),
        ("int NOT NULL DEFAULT NULL", Op.ADD_REQUIRED_COLUMN),
    ],
)
def test_add_column(definition: str, operation: Op) -> None:
    change = only(f"ALTER TABLE t ADD COLUMN a {definition}")
    assert (change.operation, change.column) == (operation, "a")


def test_drop_constraint_is_not_a_column_drop() -> None:
    result = parse("ALTER TABLE t DROP CONSTRAINT c")
    assert result.changes == []
    assert [i.operation for i in result.ignored] == ["DROP CONSTRAINT"]


def test_drop_index_is_not_a_table_drop() -> None:
    result = parse("DROP INDEX CONCURRENTLY i")
    assert result.changes == []
    assert result.unresolved == []


def test_drop_not_null_is_not_a_drop_or_a_set() -> None:
    result = parse("ALTER TABLE t ALTER COLUMN a DROP NOT NULL")
    assert result.changes == []
    assert result.unresolved == []


def test_set_default_is_not_set_not_null() -> None:
    assert parse("ALTER TABLE t ALTER COLUMN a SET DEFAULT 1").changes == []


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE t RENAME CONSTRAINT a TO b",
        "ALTER TABLE t VALIDATE CONSTRAINT c",
        "ALTER TABLE t SET SCHEMA s",
        "DO $$ BEGIN ALTER TABLE t DROP COLUMN a; END $$",
        "ALTER VIEW v RENAME TO w",
        "DROP VIEW v",
        "DROP SCHEMA s",
    ],
)
def test_unsupported_statement_is_unresolved(sql: str) -> None:
    result = parse(sql)
    assert result.changes == []
    assert len(result.unresolved) == 1
    assert result.unresolved[0].reason


def test_bad_statement_does_not_hide_the_others() -> None:
    result = parse("DROP TABLE a;\nALTER TABLE ((;\nDROP TABLE b;")
    assert [c.table for c in result.changes] == ["a", "b"]
    assert [u.location.line for u in result.unresolved] == [2]


def test_untokenizable_script_is_unresolved() -> None:
    result = parse("DROP TABLE 'oops")
    assert len(result.unresolved) == 1


@pytest.mark.parametrize("sql", ["", "-- only a comment", ";;"])
def test_empty_script(sql: str) -> None:
    result = parse(sql)
    assert (result.changes, result.unresolved, result.ignored) == ([], [], [])


def test_data_statements_and_placeholders_are_ignored() -> None:
    result = parse("DELETE FROM t WHERE a = %s AND b = %(name)s; SELECT 1")
    assert result.unresolved == []
    assert [i.operation for i in result.ignored] == ["DELETE", "SELECT"]


def test_unquoted_names_fold_to_lower_case() -> None:
    change = only('ALTER TABLE Users RENAME COLUMN Email TO "NewEmail"')
    assert (change.table, change.column, change.new_column) == ("users", "email", "NewEmail")


def test_several_actions_keep_order_and_lines() -> None:
    result = parse("ALTER TABLE t\n  DROP COLUMN a,\n  DROP COLUMN b,\n  ADD COLUMN c int")
    assert [(c.column, c.location.line) for c in result.changes] == [("a", 2), ("b", 3), ("c", 4)]


def test_drop_several_tables() -> None:
    assert [c.table for c in parse("DROP TABLE a, b").changes] == ["a", "b"]


def test_semicolon_inside_string_does_not_split() -> None:
    result = parse("UPDATE t SET a = 'x;y'; DROP TABLE b")
    assert result.unresolved == []
    assert [c.table for c in result.changes] == ["b"]


@pytest.mark.parametrize("prefix", ["", "CONSTRAINT pk "])
def test_primary_key_makes_columns_not_null(prefix: str) -> None:
    result = parse(f"ALTER TABLE t ADD {prefix}PRIMARY KEY (a, b)")
    assert [(c.operation, c.column) for c in result.changes] == [
        (Op.SET_NOT_NULL, "a"),
        (Op.SET_NOT_NULL, "b"),
    ]
