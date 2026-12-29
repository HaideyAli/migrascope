"""Cases where an analyzer could wrongly call a change safe, or wrongly call it broken."""

import pytest

from migrascope.analysis.engine import Report, check_migration, compare
from migrascope.config import Config, Status
from migrascope.core.types import Location, Unresolved
from migrascope.reports.render import to_annotations, to_json, to_markdown, to_text

MODELS = """from django.db import models

class Tag(models.Model):
    label = models.TextField()

class Customer(models.Model):
    email = models.EmailField()
    name = models.TextField(null=True)

class Order(models.Model):
    customer = models.ForeignKey(Customer, models.CASCADE, related_name="purchases")
    total = models.IntegerField()
    tags = models.ManyToManyField(Tag)
"""
CLASS = MODELS.split("class ")
TAG, CUSTOMER, ORDER = (f"class {part}" for part in CLASS[1:])
HEAD = CLASS[0]
NEW = "shop/migrations/0002_change.py"
RENAME = "RenameField('customer', 'email', 'contact')"


def migration(*operations: str, after: str = "") -> str:
    body = "".join(f"        migrations.{o},\n" for o in operations)
    needs = f"[('shop', '{after}')]" if after else "[]"
    return (
        "from django.db import migrations, models\n"
        "class Migration(migrations.Migration):\n"
        f"    dependencies = {needs}\n    operations = [\n{body}    ]\n"
    )


KEY = "('id', models.AutoField(primary_key=True))"
INITIAL = migration(
    f"CreateModel('Tag', fields=[{KEY}, ('label', models.TextField())])",
    f"CreateModel('Customer', fields=[{KEY}, ('email', models.EmailField()),"
    " ('name', models.TextField(null=True))])",
    f"CreateModel('Order', fields=[{KEY}, ('customer', models.ForeignKey('shop.Customer',"
    " models.CASCADE, related_name='purchases')), ('total', models.IntegerField()),"
    " ('tags', models.ManyToManyField('shop.Tag'))])",
)
BASE = {
    "shop/__init__.py": "",
    "shop/models.py": MODELS,
    "shop/migrations/__init__.py": "",
    "shop/migrations/0001_initial.py": INITIAL,
}


def encode(files: dict[str, str]) -> dict[str, bytes]:
    return {path: source.encode() for path, source in files.items()}


def diff(
    *operations: str,
    models: str = MODELS,
    both: dict[str, str] | None = None,
    old: dict[str, str] | None = None,
    new: dict[str, str] | None = None,
) -> Report:
    before = {**BASE, **(both or {}), **(old or {})}
    after = {**BASE, "shop/models.py": models, **(both or {}), **(new or {})}
    after[NEW] = migration(*operations, after="0001_initial")
    return compare(encode(before), encode(after), Config())


def places(report: Report, status: Status) -> list[tuple[str, int]]:
    return sorted(
        {(f.location.file, f.location.line) for f in report.findings if f.status is status}
    )


@pytest.mark.parametrize("operation", ["DeleteModel('Order')", "RenameModel('Order', 'Purchase')"])
@pytest.mark.parametrize(
    "code",
    [
        "from shop import models\nmodels.Order.objects.all()\n",
        "import shop.models\nshop.models.Order.objects.all()\n",
        "from shop.models import *\nOrder.objects.all()\n",
        "from shop import models\nclass F:\n    class Meta:\n        model = models.Order\n",
    ],
)
def test_removed_model_reached_through_its_module(operation: str, code: str) -> None:
    models = HEAD + TAG + CUSTOMER
    if "Purchase" in operation:
        models += ORDER.replace("class Order", "class Purchase")
    report = diff(operation, models=models, both={"shop/views.py": code})
    assert "shop/views.py" in {file for file, _ in places(report, Status.BREAKING)}


STATE_ONLY = "SeparateDatabaseAndState(state_operations=[migrations.RemoveField('{}', '{}')])"
WITHOUT_EMAIL = MODELS.replace("    email = models.EmailField()\n", "")


def test_state_only_change_leaves_raw_sql_alone() -> None:
    sql = {"shop/q.py": "def f(cursor):\n    cursor.execute('SELECT name FROM shop_customer')\n"}
    models = MODELS.replace("    name = models.TextField(null=True)\n", "")
    report = diff(STATE_ONLY.format("customer", "name"), models=models, both=sql)
    assert report.verdict == "ok"


def test_state_only_removal_of_a_required_column_breaks_inserts() -> None:
    operation = STATE_ONLY.format("customer", "email")
    code = "from shop.models import Customer\nCustomer.objects.create(name='x')\n"
    report = diff(operation, models=WITHOUT_EMAIL, both={"shop/views.py": code})
    assert places(report, Status.BREAKING) == [("shop/views.py", 2)]
    assert "nullable" in report.changes[0].safe_path[0]
    # Without a visible insert it is still not called safe.
    assert diff(operation, models=WITHOUT_EMAIL).verdict == "needs_review"
    # Making the column nullable first is the advice, so following it must pass.
    nullable = "AlterField('customer', 'email', models.EmailField(null=True))"
    report = diff(nullable, operation, models=WITHOUT_EMAIL, both={"shop/views.py": code})
    assert report.verdict == "ok"


def test_constants_imported_from_another_file_are_followed() -> None:
    files = {
        "shop/names.py": "F = 'email'\nQ = 'SELECT email FROM shop_customer'\n",
        "shop/again.py": "from shop.names import F\nG = F\n",
        "shop/views.py": (
            "from shop.models import Customer\nfrom shop.names import F, Q\n"
            "def f(cursor):\n    Customer.objects.values(F)\n    cursor.execute(Q)\n"
        ),
    }
    report = diff(RENAME, both=files)
    # The SQL is reported where it is written.
    assert {("shop/views.py", 4), ("shop/names.py", 2)} <= set(places(report, Status.BREAKING))
    assert report.unread_code == []


def test_skipped_files_are_counted() -> None:
    code = "from shop.models import Customer\ndef f(**kw):\n    Customer.objects.filter(**kw)\n"
    report = diff(RENAME, both={"shop/views.py": code})
    assert report.files_skipped >= 1
    assert "were skipped" in to_text(report, {})
    assert "were skipped" in to_markdown(report, {})


ADD = "AddField('order', 'quantity', models.IntegerField(default=1){})"
WITH_QUANTITY = MODELS + "    quantity = models.IntegerField(default=1)\n"


@pytest.mark.parametrize(
    "files",
    [
        {"shop/views.py": "from shop.models import Customer\ndef f(c: Customer):\n    "
         "c.purchases.create(total=1)\n"},
        {"shop/managers.py": "from django.db import models\nclass M(models.Manager):\n"
         "    def add(self, c):\n        return self.create(customer=c)\n"},
    ],
)  # fmt: skip
def test_inserts_that_never_name_the_model_are_found(files: dict[str, str]) -> None:
    models = WITH_QUANTITY
    if "shop/managers.py" in files:
        line = "    total = models.IntegerField()\n"
        models = models.replace(line, line + "    objects = M()\n")
        models = "from shop.managers import M\n" + models
        files = {**files, "shop/models.py": models.replace(WITH_QUANTITY.splitlines()[-1], "")}
    report = diff(ADD.format(""), models=models, both=files, new={"shop/models.py": models})
    [risk] = [f for f in report.findings if f.status is Status.DEPLOY_ORDER_RISK]
    assert "in 1 place" in risk.message


def test_required_field_without_a_default_needs_review_where_rows_are_made() -> None:
    code = (
        "from shop.models import Order\ndef f(c):\n    Order.objects.create(customer=c, total=1)\n"
    )
    models = MODELS + "    quantity = models.IntegerField()\n"
    operation = ADD.format(", preserve_default=False")
    report = diff(operation, models=models, both={"shop/views.py": code})
    assert places(report, Status.UNRESOLVED) == [("shop/views.py", 3)]
    # With a default in the model, Django sends it.
    report = diff(ADD.format(""), models=WITH_QUANTITY, both={"shop/views.py": code})
    assert places(report, Status.UNRESOLVED) == []


def test_required_column_is_a_risk_even_without_a_visible_insert() -> None:
    report = diff(ADD.format(""), models=WITH_QUANTITY)
    assert report.verdict == "deploy_order_risk"
    assert report.changes[0].safe_path
    to_json(report)
    to_annotations(report)


@pytest.mark.parametrize(
    ("operations", "models"),
    [
        (
            ("RenameModel('Order', 'Purchase')", "AlterModelTable('purchase', 'shop_order')"),
            MODELS.replace("class Order", "class Purchase")
            + "    class Meta:\n        db_table = 'shop_order'\n",
        ),
        (
            (RENAME, "AlterField('customer', 'contact', models.EmailField(db_column='email'))"),
            MODELS.replace("email = models.EmailField()", "contact = models.EmailField("
                           "db_column='email')"),
        ),
    ],
)  # fmt: skip
def test_keeping_the_name_in_the_database_is_no_risk(
    operations: tuple[str, ...], models: str
) -> None:
    report = diff(*operations, models=models)
    assert not places(report, Status.DEPLOY_ORDER_RISK)
    assert report.changes[0].label in ("shop_order", "shop_customer.email")


@pytest.mark.parametrize(
    "operation",
    [
        "RemoveField('order', 'tags')",
        "RenameField('order', 'tags', 'labels')",
        "RenameModel('Order', 'Purchase')",
        "DeleteModel('Order')",
    ],
)
def test_sql_on_a_join_table(operation: str) -> None:
    sql = {"shop/q.sql": "SELECT tag_id FROM shop_order_tags"}
    report = diff(operation, both=sql)
    assert ("shop/q.sql", 1) in places(report, Status.BREAKING)
    assert "None" not in " ".join(report.changes[0].safe_path)


@pytest.mark.parametrize(
    ("operations", "field"),
    [
        (
            ("RemoveField('customer', 'email')",
             "AddField('customer', 'email', models.IntegerField(null=True))"),
            "email = models.IntegerField(null=True)",
        ),
        (
            (RENAME, "AddField('customer', 'email', models.JSONField(null=True))"),
            "email = models.JSONField(null=True)\n    contact = models.EmailField()",
        ),
    ],
)  # fmt: skip
def test_a_reused_name_needs_review(operations: tuple[str, ...], field: str) -> None:
    code = "from shop.models import Customer\nCustomer.objects.filter(email='x')\n"
    models = MODELS.replace("email = models.EmailField()", field)
    report = diff(*operations, models=models, both={"shop/views.py": code})
    assert ("shop/views.py", 2) in places(report, Status.UNRESOLVED)
    assert not places(report, Status.BREAKING)
    assert places(report, Status.DEPLOY_ORDER_RISK)


def test_capital_letters_in_a_reused_field() -> None:
    base = {
        "shop/models.py": MODELS.replace("email", "eMail"),
        "shop/migrations/0001_initial.py": INITIAL.replace("email", "eMail"),
        "shop/views.py": "from shop.models import Customer\nCustomer.objects.filter(eMail='x')\n",
    }
    operations = (
        "RemoveField('customer', 'eMail')",
        "AddField('customer', 'eMail', models.TextField(null=True))",
    )
    assert not places(diff(*operations, both=base), Status.BREAKING)


def test_renaming_back_changes_nothing() -> None:
    code = {"shop/views.py": "from shop.models import Customer\nCustomer.objects.get(email=1)\n"}
    report = diff(RENAME, "RenameField('customer', 'contact', 'email')", both=code)
    assert report.verdict == "ok"


def test_running_code_that_writes_null() -> None:
    old = "from shop.models import Customer\nCustomer.objects.create(email='x', name=None)\n"
    operation = "AlterField('customer', 'name', models.TextField())"
    models = MODELS.replace("TextField(null=True)", "TextField()")
    fixed = {"shop/views.py": old.replace("None", "'y'")}
    report = diff(operation, models=models, old={"shop/views.py": old}, new=fixed)
    assert places(report, Status.DEPLOY_ORDER_RISK) == [(NEW, 5)]
    report = diff(operation, models=models, both={"shop/views.py": old})
    assert places(report, Status.BREAKING) == [("shop/views.py", 2)]


def test_single_migration_finds_what_a_comparison_finds() -> None:
    base_class = (
        "class Person(models.Model):\n    class Meta:\n        abstract = True\n"
        "    def show(self):\n        return self.email\n\n"
    )
    models = HEAD + base_class + TAG + CUSTOMER.replace("models.Model", "Person") + ORDER
    models = models.replace("    email = models.EmailField()\n", "")
    files = {**BASE, "shop/models.py": models, NEW: migration("RemoveField('customer', 'email')")}
    report = check_migration(encode(files), NEW, Config())
    assert ("shop/models.py", 7) in places(report, Status.BREAKING)

    files = {
        **BASE,
        "shop/models.py": "\n".join(x for x in MODELS.split("\n") if "ForeignKey" not in x),
        "shop/views.py": "from shop.models import Customer\ndef f(c: Customer):\n"
        "    return c.purchases.all()\n",
        NEW: migration("RemoveField('order', 'customer')"),
    }
    report = check_migration(encode(files), NEW, Config())
    assert places(report, Status.BREAKING) == [("shop/views.py", 3)]


def test_one_broken_line_is_counted_once() -> None:
    code = {"shop/views.py": "from shop.models import Customer\nCustomer.objects.get(email=1)\n"}
    operation = (
        "RunSQL('ALTER TABLE shop_customer RENAME COLUMN email TO contact', state_operations=["
        "migrations.RenameField('customer', 'email', 'contact')])"
    )
    models = MODELS.replace("email = ", "contact = ")
    report = diff(operation, models=models, both=code)
    assert report.count(Status.BREAKING) == 1
    assert to_annotations(report).count("::error") == 1


def test_moved_file_is_not_resolved_at_its_old_path() -> None:
    code = "from shop.models import Customer\nCustomer.objects.get(email=1)\n"
    models = MODELS.replace("email = ", "contact = ")
    report = diff(RENAME, models=models, old={"shop/a.py": code}, new={"shop/b.py": code})
    assert places(report, Status.BREAKING) == [("shop/b.py", 2)]
    assert places(report, Status.RESOLVED) == [("shop/models.py", 7)]


def test_migrations_that_are_not_analyzed_are_reported() -> None:
    other = {f"two/{path}": source for path, source in BASE.items()}
    clash = {f"two/{NEW}": migration(RENAME, after="0001_initial")}
    report = diff(RENAME, both=other, new=clash)
    assert f"two/{NEW}" in {u.location.file for u in report.unread_migrations}

    outside = {"db/schema/0001_x.py": migration("RemoveField('customer', 'email')")}
    after = {**BASE, **outside}
    report = compare(encode(BASE), encode(after), Config())
    assert report.verdict == "needs_review"

    after = {k: v for k, v in BASE.items() if "0001" not in k}
    report = compare(encode(BASE), encode(after), Config())
    assert "deleted" in report.unread_migrations[0].reason


@pytest.mark.parametrize(
    ("old", "new", "asks"),
    [
        ("IntegerField()", "BigIntegerField()", False),
        ("BigIntegerField()", "IntegerField()", True),
        ("CharField(max_length=100)", "CharField(max_length=200)", False),
        ("CharField(max_length=200)", "CharField(max_length=100)", True),
        ("EmailField()", "TextField()", False),
        ("PositiveIntegerField()", "IntegerField()", False),
        ("IntegerField()", "TextField()", True),
    ],
)
def test_wider_django_types_ask_nothing(old: str, new: str, asks: bool) -> None:
    code = {"shop/views.py": "from shop.models import Customer\nCustomer.objects.get(email=1)\n"}
    base = {
        "shop/models.py": MODELS.replace("EmailField()", old),
        "shop/migrations/0001_initial.py": INITIAL.replace("models.EmailField()", f"models.{old}"),
    }
    operation = f"AlterField('customer', 'email', models.{new})"
    models = MODELS.replace("EmailField()", new)
    report = diff(operation, both=code, old=base, new={**base, "shop/models.py": models})
    assert bool(places(report, Status.UNRESOLVED)) is asks


def test_names_cannot_forge_output() -> None:
    name = "shop/a|b\n::stop-commands::x`.py"
    code = "from shop.models import Customer\nCustomer.objects.get(email=1)\n"
    report = diff(RENAME, both={name: code})
    assert places(report, Status.BREAKING)
    outputs = [to_text(report, {}), to_markdown(report, {}), to_annotations(report)]
    assert not any(line.startswith("::stop") for text in outputs for line in text.splitlines())
    [row] = [r for r in outputs[1].splitlines() if "stop-commands" in r]
    assert row.replace("\\|", "").count("|") == 6


def lines(report: Report, status: Status, file: str = "shop/views.py") -> list[int]:
    return [line for path, line in places(report, status) if path == file]


VIEW = "from shop.models import Customer, Order\n"
NO_ORDER = HEAD + TAG + CUSTOMER
UNTRACKED = "SeparateDatabaseAndState(state_operations=[migrations.{}])"


def test_removed_table_is_reported_once_per_statement() -> None:
    code = VIEW + "Order.objects.filter(\n    total=1,\n    customer__email=2,\n)\n"
    report = diff("DeleteModel('Order')", both={"shop/views.py": code}, models=NO_ORDER)
    assert lines(report, Status.BREAKING) == [1, 2]


def test_other_models_reaching_a_removed_table_are_still_reported() -> None:
    code = VIEW + "Customer.objects.filter(purchases__total=1)\n"
    report = diff("DeleteModel('Order')", both={"shop/views.py": code}, models=NO_ORDER)
    assert 2 in lines(report, Status.BREAKING)


def test_a_class_that_stays_can_be_imported_and_named_in_types() -> None:
    code = (
        VIEW + "def f(order: Order):\n    try:\n        order.save()\n"
        "    except Order.DoesNotExist:\n        Order.objects.count()\n"
    )
    kept = diff("DeleteModel('Order')", both={"shop/views.py": code})
    assert lines(kept, Status.BREAKING) == [4, 6]
    gone = diff("DeleteModel('Order')", both={"shop/views.py": code}, models=NO_ORDER)
    assert {1, 2, 5} <= set(lines(gone, Status.BREAKING))


def test_running_a_stored_query_needs_the_table() -> None:
    code = VIEW + "def f():\n    rows = Order.objects.all()\n    return rows.first()\n"
    report = diff("DeleteModel('Order')", both={"shop/views.py": code})
    assert lines(report, Status.BREAKING) == [3, 4]


def test_definition_left_behind_by_a_state_only_removal_needs_review() -> None:
    report = diff(UNTRACKED.format("RemoveField('customer', 'email')"))
    assert lines(report, Status.BREAKING, "shop/models.py") == []
    assert lines(report, Status.UNRESOLVED, "shop/models.py") == [7]


def test_definition_left_behind_by_a_real_removal_is_breaking() -> None:
    report = diff("RemoveField('customer', 'email')")
    assert lines(report, Status.BREAKING, "shop/models.py") == [7]


def test_table_of_fields_on_a_model() -> None:
    model = CUSTOMER.rstrip() + "\n    phone = models.TextField(null=True)\n"
    table = "    kinds = dict(\n        email=str,\n        name=str,\n        phone=str,\n    )\n"
    initial = INITIAL.replace(
        "('name', models.TextField(null=True))",
        "('name', models.TextField(null=True)), ('phone', models.TextField(null=True))",
    )
    base = {
        "shop/models.py": HEAD + TAG + model + table + ORDER,
        "shop/migrations/0001_initial.py": initial,
    }
    after = {
        **base,
        "shop/models.py": base["shop/models.py"].replace("    email = models", "    # "),
    }
    report = diff("RemoveField('customer', 'email')", old=base, new=after)
    text = after["shop/models.py"].splitlines()
    assert lines(report, Status.BREAKING, "shop/models.py") == [
        text.index("        email=str,") + 1
    ]


@pytest.mark.parametrize(
    "code",
    [
        "def f():\n    names = ['email', 'name']\n    return Customer.objects.values(*names)\n",
        "def f():\n    data = {\n     'email': 1}\n    Customer.objects.create(**data)\n",
        "def f():\n    data = {'email': 1}\n    return Customer.objects.filter(**data)\n",
    ],
)
def test_field_names_kept_in_a_local_variable(code: str) -> None:
    report = diff("RemoveField('customer', 'email')", both={"shop/views.py": VIEW + code})
    found = lines(report, Status.BREAKING) + lines(report, Status.UNRESOLVED)
    written = next(i for i, text in enumerate((VIEW + code).splitlines(), 1) if "'email'" in text)
    assert written in found


def test_field_names_in_an_imported_list_are_reported_where_they_are_written() -> None:
    both = {
        "shop/names.py": "NAMES = [\n    'name',\n    'email',\n]\n",
        "shop/views.py": "from shop.names import NAMES\n"
        + VIEW
        + "Customer.objects.only(*NAMES)\n",
    }
    report = diff("RemoveField('customer', 'email')", both=both)
    assert lines(report, Status.BREAKING, "shop/names.py") == [3]
    assert lines(report, Status.BREAKING) == [3]


@pytest.mark.parametrize(("model", "expected"), [("order", [4, 5]), ("tag", [])])
def test_condition_belongs_to_the_query_it_is_passed_to(model: str, expected: list[int]) -> None:
    field = "    total = models.IntegerField()\n"
    column = "('total', models.IntegerField())"
    base = {
        "shop/models.py": HEAD + TAG.rstrip() + "\n" + field + "\n" + CUSTOMER + ORDER,
        "shop/migrations/0001_initial.py": INITIAL.replace(
            "('label', models.TextField())", f"('label', models.TextField()), {column}"
        ),
    }
    code = "from django.db.models import Q\nfrom shop.models import Order, Tag\n" + (
        "def f():\n    limits = Q(total=1)\n    limits &= Q(total=2)\n"
        "    return Order.objects.filter(limits)\n"
    )
    report = diff(
        f"RemoveField('{model}', 'total')", both={"shop/views.py": code}, old=base, new=base
    )
    assert lines(report, Status.BREAKING) == expected
    assert lines(report, Status.UNRESOLVED) == []


def test_installed_packages_are_not_the_projects_code() -> None:
    django = "venv/Lib/site-packages/django/db/models/"
    both = {
        django + "__init__.py": "from django.db.models.base import Model\n",
        django + "base.py": "class Model:\n    pass\n",
        "shop/views.py": VIEW + "Customer.objects.get(email=1)\n",
    }
    report = diff("RemoveField('customer', 'email')", both=both)
    assert lines(report, Status.BREAKING) == [2]
    assert any("2 files of installed packages" in p.reason for p in report.unread_code)


def test_field_added_and_removed_by_the_same_change() -> None:
    code = {"shop/views.py": VIEW + "Customer.objects.filter(phone=1)\n"}
    add = "AddField('customer', 'phone', models.TextField(null=True))"
    report = diff(add, "RemoveField('customer', 'phone')", new=code)
    assert lines(report, Status.BREAKING) == [2]
    assert not diff(add, "RemoveField('customer', 'phone')").changes


EMAIL_GONE = MODELS.replace("    email = models.EmailField()\n", "")
REMOVE_EMAIL = "RemoveField('customer', 'email')"


def check(code: str, *operations: str, models: str = MODELS) -> Report:
    files = {**BASE, "shop/models.py": models, "shop/views.py": code}
    files[NEW] = migration(*operations, after="0001_initial")
    return check_migration(encode(files), NEW, Config())


@pytest.mark.parametrize(
    "body",
    [
        "    data = {}\n    data['email'] = x\n    return Customer.objects.filter(**data)\n",
        "    data = {'name': x}\n    data['email'] = x\n    Customer.objects.create(**data)\n",
        "    names = ['name']\n    names.append('email')\n    Customer.objects.values(*names)\n",
        "    data = {}\n    data.update({'email': x})\n    Customer.objects.filter(**data)\n",
    ],
)
def test_names_added_to_a_variable_later(body: str) -> None:
    code = VIEW + "def f(x):\n" + body
    report = check(code, REMOVE_EMAIL, models=EMAIL_GONE)
    written = next(i for i, text in enumerate(code.splitlines(), 1) if "'email'" in text)
    assert lines(report, Status.BREAKING) == [written]


@pytest.mark.parametrize(
    "body",
    [
        "    data = {}\n    for k in ('email', 'name'):\n        data[k] = 1\n"
        "    Customer.objects.filter(**data)\n",
        "    if x is None:\n        x = {}\n    Customer.objects.filter(**x)  # email\n",
        "    data = {}\n    fill(data, 'email')\n    Customer.objects.filter(**data)\n",
        "    data = {}\n    data.update(x)\n    Customer.objects.filter(**data)  # email\n",
        "    names = []\n    names.extend(x)\n    Customer.objects.values(*names)  # email\n",
    ],
)
def test_names_that_cannot_be_followed_are_mentioned(body: str) -> None:
    report = check(VIEW + "def f(x):\n" + body, REMOVE_EMAIL, models=EMAIL_GONE)
    assert report.unread_code


@pytest.mark.parametrize(
    "use",
    [
        "Tag.objects.filter(c)\n    return qs.filter(c)",
        "Tag.objects.filter(c)\n    return only(c)",
        "Tag.objects.filter(c)\n    c = narrow(c)\n    return Tag.objects.filter(c)",
        "Tag.objects.filter(c)\n    d = c\n    return Order.objects.filter(d)",
        "Tag.objects.filter(c)\n    return Order.objects.aggregate(n=Count('id', filter=c))",
    ],
)
def test_condition_that_may_reach_another_query(use: str) -> None:
    tag = TAG.rstrip() + "\n    total = models.IntegerField()\n\n"
    column = "('label', models.TextField()), ('total', models.IntegerField())"
    files = {
        **BASE,
        "shop/models.py": HEAD + tag + CUSTOMER + ORDER,
        "shop/migrations/0001_initial.py": INITIAL.replace("('label', models.TextField())", column),
        "shop/views.py": "from django.db.models import Count, Q\n"
        "from shop.models import Order, Tag\n"
        f"def f(qs):\n    c = Q(total=1)\n    {use}\n",
        NEW: migration("RemoveField('order', 'total')", after="0001_initial"),
    }
    report = check_migration(encode(files), NEW, Config())
    assert 4 in lines(report, Status.BREAKING) + lines(report, Status.UNRESOLVED)


def test_joined_conditions_still_belong_to_one_query() -> None:
    code = (
        "from functools import reduce\nfrom operator import or_\n"
        "from django.db.models import Q\nfrom shop.models import Customer, Order\n"
        "def f(rows):\n    c = Q(email=1)\n    c = reduce(or_, [Q(name=r) for r in rows], c)\n"
        "    return Customer.objects.filter(c)\n"
    )
    models = MODELS.replace("total = models.IntegerField()", "email = models.IntegerField()")
    initial = INITIAL.replace(
        "('total', models.IntegerField())", "('email', models.IntegerField())"
    )
    base = {"shop/models.py": models, "shop/migrations/0001_initial.py": initial}
    both = {"shop/views.py": code}
    other = diff("RemoveField('order', 'email')", old=base, new=base, both=both)
    assert lines(other, Status.BREAKING) == []
    own = diff("RemoveField('customer', 'email')", old=base, new=base, both=both)
    assert lines(own, Status.BREAKING) == [6]


def test_query_filtered_by_itself_does_not_hide_the_file() -> None:
    code = (
        "from django.db.models import Q\n"
        + VIEW
        + (
            "def f(rows):\n    rows = rows.search(Q(email=1)).exclude(Q(pk__in=rows))\n"
            "    return rows\n"
            "def g():\n    return Customer.objects.filter(email=2)\n"
        )
    )
    assert 7 in lines(check(code, REMOVE_EMAIL), Status.BREAKING)


def test_a_file_that_could_not_be_analyzed_is_not_safe() -> None:
    report = Report(migrations=[])
    assert report.verdict == "ok"
    place = Location("a.py", 1)
    report.unread_code.append(
        Unresolved(location=place, reason="internal error, file not analyzed")
    )
    assert report.verdict == "needs_review"


def test_two_queries_in_one_statement_are_two_findings() -> None:
    code = VIEW + (
        "def f(r):\n    return render(r, 't', {\n        'all': Order.objects.all(),\n"
        "        'vip': Customer.objects.filter(purchases__total__gt=1),\n    })\n"
    )
    report = diff("DeleteModel('Order')", both={"shop/views.py": code}, models=NO_ORDER)
    assert lines(report, Status.BREAKING) == [1, 4, 5]


def test_a_line_that_is_still_there_is_not_resolved() -> None:
    old = VIEW + "def f(o: Order):\n    g(\n        1,\n        o.total,\n    )\n"
    new = old.replace("        1,", "        Order,")
    report = diff("DeleteModel('Order')", old={"shop/views.py": old}, new={"shop/views.py": new})
    assert 5 not in lines(report, Status.RESOLVED)


def test_possible_use_of_a_field_that_was_only_there_briefly() -> None:
    code = VIEW + "def f(c):\n    return c.phone\n"
    add = "AddField('customer', 'phone', models.TextField(null=True))"
    rename = "RenameField('customer', 'phone', 'mobile')"
    models = MODELS.replace("    name =", "    mobile = models.TextField(null=True)\n    name =")
    report = diff(add, rename, new={"shop/views.py": code}, models=models)
    assert lines(report, Status.UNRESOLVED) == [3]


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("DROP TABLE shop_order", "Order.objects.count()"),
        ("ALTER TABLE shop_order RENAME TO shop_purchase", "Order.objects.count()"),
        ("ALTER TABLE shop_order DROP COLUMN customer_id", "Order.objects.get().customer"),
        ("ALTER TABLE shop_order DROP COLUMN customer_id", "Customer.objects.get().purchases"),
    ],
)
def test_raw_sql_changes_are_matched_with_the_models_behind_them(sql: str, code: str) -> None:
    report = check(f"from shop.models import *\n{code}\n", f"RunSQL('{sql}')")
    assert lines(report, Status.BREAKING) == [2]


@pytest.mark.parametrize("path", ["shop/legacy/names.py", "shop/migrations/names.py"])
def test_nothing_is_reported_in_files_that_are_not_checked(path: str) -> None:
    module = path.removesuffix(".py").replace("/", ".")
    files = {
        **BASE,
        path: "NAMES = ['email']\n",
        "shop/legacy/__init__.py": "",
        "shop/views.py": f"from {module} import NAMES\n{VIEW}"
        "Customer.objects.only(*NAMES)  # email\n",
        NEW: migration(REMOVE_EMAIL, after="0001_initial"),
    }
    report = check_migration(encode(files), NEW, Config(ignore=("shop/legacy/*",)))
    assert lines(report, Status.BREAKING) == [3]
    assert lines(report, Status.BREAKING, path) == []
