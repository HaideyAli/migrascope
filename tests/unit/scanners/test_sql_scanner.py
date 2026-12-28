import pytest

from migrascope.core.types import Access, Confidence
from migrascope.scanners.sql import SqlScan, scan_sql
from migrascope.schema.state import Column, Database, Table

SCHEMA = {
    "customers": ["id", "email", "name", "team_id"],
    "employees": ["id", "email", "manager_id"],
    "orders": ["id", "customer_id", "total"],
}


def scan(sql: str) -> SqlScan:
    tables = {name: Table({c: Column() for c in columns}) for name, columns in SCHEMA.items()}
    return scan_sql(sql, "q.sql", Database(tables))


def columns(sql: str) -> list[tuple[str, str]]:
    result = scan(sql)
    assert result.unresolved == []
    return sorted((r.table, r.column) for r in result.references if r.column is not None)


def test_alias_separates_same_column_on_two_tables() -> None:
    result = scan("SELECT c.email, e.email FROM customers c JOIN employees e ON c.id = e.id")
    emails = [r for r in result.references if r.column == "email"]
    assert [(r.table, r.confidence) for r in emails] == [
        ("customers", Confidence.HIGH),
        ("employees", Confidence.HIGH),
    ]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT email FROM customers", [("customers", "email")]),
        ("SELECT customers.email FROM customers", [("customers", "email")]),
        ("SELECT EMAIL FROM Customers", [("customers", "email")]),
        ("SELECT email FROM public.customers", [("customers", "email")]),
        (
            "SELECT total FROM orders JOIN customers ON customer_id = customers.id",
            [("customers", "id"), ("orders", "customer_id"), ("orders", "total")],
        ),
        ("SELECT x.email FROM (SELECT email FROM customers) x", [("customers", "email")]),
        ("WITH x AS (SELECT email FROM customers) SELECT email FROM x", [("customers", "email")]),
        ("WITH customers AS (SELECT 1 AS email) SELECT email FROM customers", []),
        ("WITH x(e) AS (SELECT email FROM customers) SELECT e FROM x", [("customers", "email")]),
        (
            "SELECT id FROM orders WHERE EXISTS (SELECT 1 FROM employees WHERE manager_id = total)",
            [("employees", "manager_id"), ("orders", "id"), ("orders", "total")],
        ),
        (
            "SELECT email FROM customers UNION SELECT email FROM employees ORDER BY email",
            [("customers", "email"), ("employees", "email")],
        ),
        ("SELECT upper(name) AS total FROM customers ORDER BY total", [("customers", "name")]),
        (
            "SELECT c.id FROM customers c, LATERAL (SELECT total FROM orders o"
            " WHERE o.customer_id = c.team_id) t",
            [
                ("customers", "id"),
                ("customers", "team_id"),
                ("orders", "customer_id"),
                ("orders", "total"),
            ],
        ),
        (
            "SELECT 1 FROM customers JOIN employees USING (email)",
            [("customers", "email"), ("employees", "email")],
        ),
        ("DELETE FROM orders WHERE total < %s", [("orders", "total")]),
        (
            "DELETE FROM orders o USING customers c WHERE o.customer_id = c.id",
            [("customers", "id"), ("orders", "customer_id")],
        ),
        (
            "SELECT id FROM customers WHERE email = %(email)s",
            [("customers", "email"), ("customers", "id")],
        ),
    ],
)
def test_columns_are_resolved(sql: str, expected: list[tuple[str, str]]) -> None:
    assert columns(sql) == expected


def access(sql: str) -> dict[str | None, Access]:
    result = scan(sql)
    assert result.unresolved == []
    return {r.column: r.access for r in result.references}


def test_update_writes_the_target_and_reads_the_rest() -> None:
    found = access("UPDATE customers SET email = name WHERE id = 1 RETURNING team_id")
    assert found == {
        None: Access.WRITE,
        "email": Access.WRITE,
        "name": Access.READ,
        "id": Access.READ,
        "team_id": Access.READ,
    }


def test_update_from_assigns_to_the_updated_table_only() -> None:
    sql = "UPDATE customers c SET email = e.email FROM employees e WHERE e.id = c.id"
    writes = [r for r in scan(sql).references if r.column and r.access is Access.WRITE]
    assert [(r.table, r.column) for r in writes] == [("customers", "email")]


def test_insert_with_conflict() -> None:
    sql = (
        "INSERT INTO customers (id, email) VALUES (1, 'a')"
        " ON CONFLICT (id) DO UPDATE SET name = excluded.email"
    )
    found = {(r.column, r.access) for r in scan(sql).references if r.column}
    assert found == {
        ("id", Access.WRITE),
        ("email", Access.WRITE),
        ("id", Access.READ),
        ("name", Access.WRITE),
        ("email", Access.READ),
    }


def test_insert_select_does_not_mix_scopes() -> None:
    sql = "INSERT INTO orders (total) SELECT team_id FROM customers"
    assert columns(sql) == [("customers", "team_id"), ("orders", "total")]


@pytest.mark.parametrize(
    "sql", ["SELECT * FROM customers", "SELECT c.* FROM customers c", "SELECT c FROM customers c"]
)
def test_every_column_is_low_confidence(sql: str) -> None:
    [star] = [r for r in scan(sql).references if r.column is not None]
    assert (star.table, star.column, star.confidence) == ("customers", "*", Confidence.LOW)


def test_insert_without_columns_uses_every_column() -> None:
    result = scan("INSERT INTO orders VALUES (1, 2, 3)")
    assert [r.column for r in result.references] == [None, "*"]


def test_unknown_table_lowers_confidence() -> None:
    [_, column] = scan("SELECT email FROM leads").references
    assert (column.table, column.column, column.confidence) == ("leads", "email", Confidence.MEDIUM)


def test_unknown_table_beside_a_known_one() -> None:
    result = scan("SELECT nickname FROM customers JOIN leads ON true")
    [column] = [r for r in result.references if r.column]
    assert (column.table, column.confidence) == ("leads", Confidence.LOW)


def test_ambiguous_column_reports_each_table() -> None:
    result = scan("SELECT email FROM customers, employees")
    found = [(r.table, r.confidence) for r in result.references if r.column]
    assert found == [("customers", Confidence.LOW), ("employees", Confidence.LOW)]


def test_column_missing_from_the_schema() -> None:
    [_, column] = scan("SELECT nickname FROM customers").references
    assert (column.column, column.confidence) == ("nickname", Confidence.LOW)
    assert len(scan("SELECT nickname FROM customers, orders").unresolved) == 1


@pytest.mark.parametrize(
    "sql",
    ["SELECT z.email FROM customers c", "DO $$ BEGIN END $$", "SELECT FROM WHERE", "\\i other.sql"],
)
def test_unresolved_is_reported(sql: str) -> None:
    assert len(scan(sql).unresolved) == 1


def test_psql_commands_do_not_stop_the_scan() -> None:
    result = scan("\\connect shop\nSELECT email FROM customers;")
    assert result.unresolved == []
    assert [(r.column, r.location.line) for r in result.references] == [(None, 2), ("email", 2)]


def test_lines_are_exact() -> None:
    result = scan("SELECT id,\n  email\nFROM customers\nWHERE name = 'x'")
    assert {r.column: r.location.line for r in result.references} == {
        "id": 1,
        "email": 2,
        None: 3,
        "name": 4,
    }


def test_definitions() -> None:
    sql = (
        "CREATE TABLE leads (id int, email text, team int REFERENCES customers (id));"
        "CREATE INDEX i ON customers (lower(email));"
        "CREATE VIEW v AS SELECT total FROM orders"
    )
    result = scan(sql)
    found = {(r.table, r.column, r.access) for r in result.references if r.column}
    assert found == {
        ("leads", "id", Access.DEFINE),
        ("leads", "email", Access.DEFINE),
        ("leads", "team", Access.DEFINE),
        ("customers", "id", Access.DEFINE),
        ("customers", "email", Access.DEFINE),
        ("orders", "total", Access.READ),
    }


def test_merge() -> None:
    result = scan(
        "MERGE INTO customers c USING employees e ON c.id = e.id"
        " WHEN MATCHED THEN UPDATE SET email = e.email"
        " WHEN NOT MATCHED THEN INSERT (name) VALUES (e.manager_id)"
    )
    assert result.unresolved == []
    writes = {(r.table, r.column) for r in result.references if r.access is Access.WRITE}
    assert writes == {("customers", None), ("customers", "email"), ("customers", "name")}
    reads = {(r.table, r.column) for r in result.references if r.access is Access.READ}
    assert {("employees", "email"), ("employees", "manager_id")} <= reads


def test_star_covers_every_table_even_after_an_unknown_one() -> None:
    found = columns("SELECT * FROM mystery, customers")
    assert found == [("customers", "*"), ("mystery", "*")]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT x.email FROM (SELECT * FROM customers) x", ("customers", "email")),
        ("WITH x AS (SELECT * FROM customers) SELECT email FROM x", ("customers", "email")),
        (
            "SELECT upper(name) AS total FROM orders, customers ORDER BY total + 1",
            ("orders", "total"),
        ),
        ("SELECT lower(email) AS email FROM customers GROUP BY email", ("customers", "email")),
        ("ALTER TABLE customers ADD CONSTRAINT u UNIQUE (email)", ("customers", "email")),
        (
            "ALTER TABLE customers ADD CONSTRAINT f FOREIGN KEY (team_id) REFERENCES orders (id)",
            ("customers", "team_id"),
        ),
        ("COMMENT ON COLUMN customers.email IS 'x'", ("customers", "email")),
        ("COPY customers (id, email) FROM stdin", ("customers", "email")),
        ("SELECT 1 FROM customers NATURAL JOIN employees", ("employees", "email")),
        ("SELECT 1 FROM customers JOIN mystery USING (email)", ("mystery", "email")),
        (
            "ALTER TABLE customers ALTER COLUMN email TYPE text USING name::text",
            ("customers", "name"),
        ),
        ("SELECT a.t.x, b.t.x FROM a.t, b.t", ("b.t", "x")),
    ],
)
def test_less_common_places_a_column_is_named(sql: str, expected: tuple[str, str]) -> None:
    assert expected in columns(sql)


def test_bare_order_by_can_mean_an_output_column() -> None:
    assert columns("SELECT upper(name) AS total FROM customers, orders ORDER BY total") == [
        ("customers", "name")
    ]


def test_column_the_schema_lacks_is_low_confidence() -> None:
    found = [r for r in scan("SELECT c.gone FROM customers c").references if r.column == "gone"]
    assert [r.confidence for r in found] == [Confidence.LOW]


def test_correlated_column_with_an_unknown_inner_table_reports_both() -> None:
    result = scan("SELECT 1 FROM orders WHERE EXISTS (SELECT 1 FROM mystery WHERE total = 1)")
    found = {(r.table, r.confidence) for r in result.references if r.column == "total"}
    assert found == {("mystery", Confidence.LOW), ("orders", Confidence.LOW)}


def test_column_named_like_its_table() -> None:
    database = Database({"status": Table({"status": Column()})})
    found = scan_sql("SELECT status FROM status", "q.sql", database).references
    assert [(r.column, r.confidence) for r in found if r.column] == [("status", Confidence.HIGH)]
