"""End-to-end checks on small projects: which lines break, and what the verdict is."""

import pytest

from migrascope.analysis.engine import Report, check_migration, compare
from migrascope.config import Config, Severity, Status
from migrascope.core.types import Confidence

MODELS = """from django.db import models

class Customer(models.Model):
    email = models.EmailField()
    name = models.TextField()

class Order(models.Model):
    customer = models.ForeignKey(Customer, models.CASCADE)
    total = models.IntegerField()

class Staff(models.Model):
    email = models.EmailField()
"""
VIEWS = """from shop.models import Customer, Order, Staff

def show(customer: Customer):
    return customer.email

def page(request):
    return show(Customer.objects.get(email=request.GET["email"]))

def staff(s: Staff):
    return s.email

def orders():
    return Order.objects.filter(customer__email="x")
"""


def migration(*operations: str, after: str = "") -> str:
    body = ",\n        ".join(f"migrations.{o}" for o in operations)
    dependencies = f"[('shop', '{after}')]" if after else "[]"
    return (
        "from django.db import migrations, models\n"
        "class Migration(migrations.Migration):\n"
        f"    dependencies = {dependencies}\n    operations = [\n        {body}\n    ]\n"
    )


INITIAL = migration(
    "CreateModel('Customer', fields=[('id', models.AutoField(primary_key=True)),"
    " ('email', models.EmailField()), ('name', models.TextField())])",
    "CreateModel('Order', fields=[('id', models.AutoField(primary_key=True)),"
    " ('customer', models.ForeignKey('shop.Customer', models.CASCADE)),"
    " ('total', models.IntegerField())])",
    "CreateModel('Staff', fields=[('id', models.AutoField(primary_key=True)),"
    " ('email', models.EmailField())])",
)
BASE = {
    "shop/__init__.py": "",
    "shop/models.py": MODELS,
    "shop/views.py": VIEWS,
    "shop/migrations/__init__.py": "",
    "shop/migrations/0001_initial.py": INITIAL,
}
NEW = "shop/migrations/0002_change.py"


def encode(files: dict[str, str]) -> dict[str, bytes]:
    return {path: source.encode() for path, source in files.items()}


def diff(*operations: str, config: Config | None = None, **changed: str) -> Report:
    """Compare the base project with one that adds a migration and changes some files."""
    names = {"models": "shop/models.py", "views": "shop/views.py", "query": "shop/query.sql"}
    head = {**BASE, NEW: migration(*operations, after="0001_initial")}
    head |= {names.get(key, key): source for key, source in changed.items()}
    return compare(encode(BASE), encode(head), config or Config())


def places(report: Report, status: Status) -> list[tuple[str, int]]:
    found = {(f.location.file, f.location.line) for f in report.findings if f.status is status}
    return sorted(found)


RENAME = "RenameField('customer', 'email', 'contact')"
RENAMED_MODELS = MODELS.replace("    email", "    contact", 1)


def test_code_that_still_uses_a_renamed_field_breaks() -> None:
    report = diff(RENAME, models=RENAMED_MODELS)
    assert places(report, Status.BREAKING) == [
        ("shop/views.py", 4),
        ("shop/views.py", 7),
        ("shop/views.py", 13),
    ]
    # Staff.email has the same name and is untouched.
    assert ("shop/views.py", 10) not in places(report, Status.BREAKING)
    assert places(report, Status.RESOLVED) == [("shop/models.py", 4)]
    assert report.verdict == "breaking"
    assert report.fails(Config()) and not report.fails(Config(fail_on="never"))


def test_updated_code_leaves_only_a_deploy_order_risk() -> None:
    views = VIEWS.replace("customer.email", "customer.contact").replace("(email=", "(contact=")
    views = views.replace("customer__email", "customer__contact")
    report = diff(RENAME, models=RENAMED_MODELS, views=views)
    assert places(report, Status.BREAKING) == []
    assert len(places(report, Status.RESOLVED)) == 4
    assert places(report, Status.DEPLOY_ORDER_RISK) == [(NEW, 5)]
    assert report.verdict == "deploy_order_risk"
    assert not report.fails(Config()) and report.fails(Config(fail_on="risk"))


def test_field_kept_by_its_column_name_changes_nothing_in_the_database() -> None:
    models = MODELS.replace(
        "    email = models.EmailField()", '    contact = models.EmailField(db_column="email")', 1
    )
    report = diff(
        "AlterField('customer', 'email', models.EmailField(db_column='email'))",
        RENAME,
        models=models,
        query="SELECT email FROM shop_customer;",
    )
    assert ("shop/query.sql", 1) not in places(report, Status.BREAKING)
    assert ("shop/views.py", 4) in places(report, Status.BREAKING)
    assert places(report, Status.DEPLOY_ORDER_RISK) == []


def test_adding_an_optional_field_is_fine() -> None:
    models = MODELS.replace("    total", "    note = models.TextField(null=True)\n    total")
    report = diff("AddField('order', 'note', models.TextField(null=True))", models=models)
    assert report.findings == []
    assert report.verdict == "ok"


def test_sql_uses_break_by_column() -> None:
    report = diff(
        "RemoveField('customer', 'name')",
        models=MODELS.replace("    name = models.TextField()\n", ""),
        query="SELECT c.name, s.email FROM shop_customer c, shop_staff s;\nSELECT 1;",
    )
    assert places(report, Status.BREAKING) == [("shop/query.sql", 1)]


def test_deleted_model_is_still_recognized_by_its_import() -> None:
    models = MODELS[: MODELS.index("class Staff")]
    report = diff("DeleteModel('Staff')", models=models)
    assert places(report, Status.BREAKING) == [
        ("shop/views.py", 1),
        ("shop/views.py", 9),
        ("shop/views.py", 10),
    ]


def test_renamed_model_keeps_its_uses_apart_from_the_new_one() -> None:
    models = MODELS.replace("class Staff", "class Employee")
    views = VIEWS + "\nfrom shop.models import Employee\nEmployee.objects.filter(email='x')\n"
    report = diff("RenameModel('Staff', 'Employee')", models=models, views=views)
    assert places(report, Status.BREAKING) == [
        ("shop/views.py", 1),
        ("shop/views.py", 9),
        ("shop/views.py", 10),
    ]


def test_removed_relation_breaks_its_reverse_side() -> None:
    models = MODELS.replace("    customer = models.ForeignKey(Customer, models.CASCADE)\n", "")
    views = "from shop.models import Customer\ndef f(c: Customer):\n    return c.order_set.all()\n"
    report = diff("RemoveField('order', 'customer')", models=models, views=views)
    assert places(report, Status.BREAKING) == [("shop/views.py", 3)]


def test_property_with_the_old_name_keeps_attribute_access_working() -> None:
    models = RENAMED_MODELS.replace(
        "class Order",
        "    @property\n    def email(self):\n        return self.contact\n\nclass Order",
    )
    report = diff(RENAME, models=models)
    # Reading customer.email works through the property. Filtering by it does not.
    assert places(report, Status.BREAKING) == [("shop/views.py", 7), ("shop/views.py", 13)]


def test_renaming_twice_and_reusing_a_name() -> None:
    models = MODELS.replace("    email", "    mail", 1)
    report = diff(RENAME, "RenameField('customer', 'contact', 'mail')", models=models)
    assert ("shop/views.py", 4) in places(report, Status.BREAKING)
    # The removed name comes back as another column, so its uses still run.
    models = MODELS.replace("    email = models.EmailField()\n", "", 1).replace("name =", "email =")
    report = diff(
        "RemoveField('customer', 'email')",
        "RenameField('customer', 'name', 'email')",
        models=models,
    )
    assert places(report, Status.BREAKING) == []


def test_what_the_same_migrations_create_is_not_reported() -> None:
    report = diff(
        "CreateModel('Tag', fields=[('id', models.AutoField(primary_key=True)),"
        " ('label', models.TextField())])",
        "RenameField('tag', 'label', 'title')",
        "AddField('customer', 'age', models.IntegerField(null=True))",
        "RemoveField('customer', 'age')",
    )
    assert report.changes == []


def test_required_column_breaks_inserts_that_omit_it() -> None:
    add = "AddField('customer', 'age', models.IntegerField(default=0))"
    models = MODELS.replace("    name", "    age = models.IntegerField(default=0)\n    name", 1)
    views = VIEWS + "\ndef add():\n    Customer.objects.create(email='x')\n"
    old = {
        **BASE,
        "shop/views.py": views,
        "shop/query.sql": "INSERT INTO shop_customer (email) VALUES ('x');",
    }
    head = {**old, NEW: migration(add, after="0001_initial"), "shop/models.py": models}
    report = compare(encode(old), encode(head), Config())
    assert places(report, Status.BREAKING) == [("shop/query.sql", 1)]
    head["shop/query.sql"] = "INSERT INTO shop_customer (email, age) VALUES ('x', 1);"
    report = compare(encode(old), encode(head), Config())
    assert report.verdict == "deploy_order_risk"


def test_not_null_asks_about_writers() -> None:
    initial = INITIAL.replace("models.TextField()", "models.TextField(null=True)")
    views = (
        "from shop.models import Customer\n"
        "def f(c: Customer):\n    c.name = g()\n    print(c.name)\n"
    )
    old = {**BASE, "shop/migrations/0001_initial.py": initial, "shop/views.py": views}
    new = {
        **old,
        NEW: migration("AlterField('customer', 'name', models.TextField())", after="0001_initial"),
    }
    report = compare(encode(old), encode(new), Config())
    assert places(report, Status.UNRESOLVED) == [("shop/views.py", 3)]
    assert report.verdict == "needs_review"


def test_unknown_type_is_never_called_breaking() -> None:
    report = diff(RENAME, models=RENAMED_MODELS, views="def f(x):\n    return x.email\n")
    # Staff.email still exists, so this may be fine.
    [finding] = [
        f
        for f in report.findings
        if f.location.file == "shop/views.py" and f.status is not Status.RESOLVED
    ]
    assert (finding.status, finding.confidence) == (Status.UNRESOLVED, Confidence.LOW)


def test_test_files_are_rated_lower_and_ignored_files_are_left_out() -> None:
    code = "from shop.models import Customer\nCustomer.objects.filter(email='x')\n"
    files = {"shop/tests/test_a.py": code, "scripts/old.py": code}
    report = diff(RENAME, models=RENAMED_MODELS, config=Config(ignore=("scripts/*",)), **files)
    severity = {f.location.file: f.severity for f in report.findings if f.status is Status.BREAKING}
    assert severity == {"shop/views.py": Severity.CRITICAL, "shop/tests/test_a.py": Severity.LOW}


def test_every_finding_has_a_path_and_callers_are_followed() -> None:
    urls = "from shop.views import page\n\ndef route():\n    return page(None)\n"
    report = diff(RENAME, models=RENAMED_MODELS, **{"shop/urls.py": urls})
    for finding in report.findings:
        place = finding.reference.location if finding.reference else finding.location
        assert finding.path[0] == "column shop_customer.email"
        assert finding.path[-1] == f"line {place.file}:{place.line}"
    [first] = [f for f in report.findings if f.location.line == 4 and f.status is Status.BREAKING]
    assert first.path[1:3] == (
        "field shop.Customer.email",
        "function shop/views.py::show",
    )
    assert first.callers == ("shop/views.py::page", "shop/urls.py::route")


def test_moved_lines_are_not_counted_as_resolved() -> None:
    report = diff(RENAME, models=RENAMED_MODELS, views="# a comment\n\n" + VIEWS)
    assert places(report, Status.RESOLVED) == [("shop/models.py", 4)]


def test_single_migration_against_current_code() -> None:
    files = encode({**BASE, NEW: migration(RENAME, after="0001_initial")})
    report = check_migration(files, NEW, Config())
    assert places(report, Status.BREAKING) == [
        ("shop/models.py", 4),
        ("shop/views.py", 4),
        ("shop/views.py", 7),
        ("shop/views.py", 13),
    ]


def test_changes_that_cannot_be_read_are_reported() -> None:
    report = diff("RunPython(forward)", "Custom()")
    assert report.unread_migrations
    assert report.verdict == "needs_review"
    edited = {**BASE, "shop/migrations/0001_initial.py": INITIAL + "\n# edited\n"}
    assert compare(encode(BASE), encode(edited), Config()).unread_migrations


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [("varchar(10)", "varchar(20)", 0), ("varchar(20)", "varchar(10)", 1), ("int", "bigint", 0)],
)
def test_type_changes_that_lose_nothing_are_not_reported(old: str, new: str, expected: int) -> None:
    base = encode(
        {
            "db/migrations/1_a.sql": f"CREATE TABLE t (a {old});",
            "q.sql": "SELECT a FROM t;",
        }
    )
    change = f"ALTER TABLE t ALTER COLUMN a TYPE {new};".encode()
    report = compare(base, {**base, "db/migrations/2_b.sql": change}, Config())
    assert len(places(report, Status.UNRESOLVED)) == expected
