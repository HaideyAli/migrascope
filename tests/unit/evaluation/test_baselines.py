import pytest

from benchmarks.baselines import keyword, regex
from benchmarks.cases import Case, load_cases


def case(field: str | None = "email", model: str = "OrderLine") -> Case:
    operation = "RemoveField" if field else "DeleteModel"
    return Case(
        "o/p", "c" * 40, "p" * 40, "shop", operation, model, field, None, "both", "m.py", 1,
        "main", None,
    )  # fmt: skip


def lines(tool: object, source: str, target: Case, path: str = "shop/x.py") -> list[int]:
    assert callable(tool)
    return [p.line for p in tool(target, {path: source.encode()})]


def test_keyword_matches_whole_words_only() -> None:
    assert lines(keyword.predict, "email\nemails\nx.email = 1\n# email", case()) == [1, 3, 4]


def test_migrations_and_other_files_are_skipped() -> None:
    files = {"shop/migrations/0001.py": b"email", "a.html": b"email", "q.sql": b"email"}
    assert [p.file for p in keyword.predict(case(), files)] == ["q.sql"]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("line.email", True),
        ("line.email_id", True),
        ("qs.filter(email='x')", True),
        ("qs.filter(line__email__icontains='x')", True),
        ("qs.order_by('-email')", True),
        ("email = models.EmailField()", True),
        ("line.get_email_display()", True),
        ("'SELECT email FROM t'", True),
        ("def resolve_email(self):", True),
        ("    email: str", True),
        ("qs.extra(order_by=['email desc'])", True),
        ("'select email from t'", True),
        ("# line.email", False),
        ("'please send an email to us'", False),
        ("line.emails", False),
        ("if email == 1:", False),
    ],
)
def test_regex_field_rules(code: str, expected: bool) -> None:
    source = f"from x import OrderLine\n{code}\n"
    assert lines(regex.predict, source, case()) == ([2] if expected else [])


def test_regex_skips_files_that_never_mention_the_model() -> None:
    assert lines(regex.predict, "user.email\n", case()) == []
    assert lines(regex.predict, "OrderLineForm().email\n", case()) == [1]
    assert lines(regex.predict, "qs.filter(line__email=1)\nuser.email\n", case()) == [1]


@pytest.mark.parametrize("name", ["OrderLine", "order_line", "order_lines", "shop_orderline"])
def test_regex_recognizes_model_spellings(name: str) -> None:
    assert lines(regex.predict, f"{name}.email\n", case()) == [1]


def test_regex_trusts_a_field_name_that_is_defined_once() -> None:
    files = {"shop/models.py": b"class A:\n    email = EmailField()\n", "b.py": b"user.email"}
    assert [p.file for p in regex.predict(case(), files)] == ["b.py", "shop/models.py"]
    files["c.py"] = b"class B:\n    email = TextField()\n"
    assert regex.predict(case(), files) == []


def test_regex_reads_sql_that_spans_lines() -> None:
    source = 'x = """\n  select a,\n  email\n  from shop_orderline\n"""\n"""\nour email\n"""\n'
    assert lines(regex.predict, source, case()) == [3]
    assert lines(regex.predict, "select a,\nemail\nfrom shop_orderline", case(), "q.sql") == [2]


def test_regex_model_rules() -> None:
    source = "\n".join(
        [
            "from shop.models import OrderLine",
            "fk = ForeignKey('shop.OrderLine')",
            "order.orderline_set.all()",
            "sql = 'SELECT 1 FROM shop_orderline'",
            "# OrderLine is old",
            "OrderLineForm()",
            "Order.objects.filter(orderline__total=1)",
            "Order.objects.filter(orderline=line)",
            "def f(line: 'OrderLine | None'): ...",
            "patch('shop.models.OrderLine')",
        ]
    )
    assert lines(regex.predict, source, case(field=None)) == [1, 2, 3, 4, 7, 8, 9, 10]


def test_development_case_ids_are_unique() -> None:
    ids = [c.id for c in load_cases("dev")]
    assert len(ids) == len(set(ids))


def test_regex_handles_long_runs_of_underscores_quickly() -> None:
    source = f"OrderLine\nprint('{'_' * 5000}')\nx.email\n"
    assert lines(regex.predict, source, case()) == [3]
    assert lines(regex.predict, source, case(field=None)) == [1]
