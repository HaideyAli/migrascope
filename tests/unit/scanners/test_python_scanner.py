# ruff: noqa: E501
"""Each example marks what every line should report.

``#: Order.email`` lists the exact fields and models expected on that line. A line without a
marker must report nothing, so every example also checks for false alarms. ``?`` marks LOW
confidence and ``!`` an Unresolved record.
"""

import re

import pytest

from migrascope.core.types import ANY_TABLE, Access, Confidence, Reference
from migrascope.scanners.python.models import ModelIndex
from migrascope.scanners.python.project import Project
from migrascope.scanners.python.scanner import FileScan, PythonScanner
from migrascope.scanners.scan import scan_project
from migrascope.schema.state import Column, Database, Table

MODELS = """
from django.conf import settings
from django.db import models
from shop.managers import OrderManager

class Stamped(models.Model):
    created = models.DateTimeField()

    class Meta:
        abstract = True

    def age(self):
        return self.created

class Customer(models.Model):
    email = models.EmailField()
    name = models.TextField()
    referrer = models.ForeignKey("self", models.CASCADE, null=True, related_name="referred")

class Order(Stamped):
    customer = models.ForeignKey(Customer, models.CASCADE, related_name="orders")
    total = models.IntegerField()
    status = models.CharField(max_length=9, choices=[])
    tags = models.ManyToManyField("shop.Tag")
    objects = OrderManager()

    @property
    def buyer(self):
        return self.customer

    def first_line(self) -> "OrderLine":
        return self.lines.first()

class OrderLine(models.Model):
    order = models.ForeignKey(Order, models.CASCADE, related_name="lines")
    price_amount = models.DecimalField()
    price_currency = models.CharField(max_length=3)
    price = MoneyField(amount_field="price_amount", currency_field="price_currency")

class Tag(models.Model):
    label = models.TextField()

class Invoice(models.Model):
    order = models.OneToOneField(Order, models.CASCADE)
    number = models.TextField(db_column="invoice_no")
"""
MANAGERS = """
from django.db import models

class OrderQuerySet(models.QuerySet):
    def paid(self):
        return self.filter(status="paid")

OrderManager = models.Manager.from_queryset(OrderQuerySet)
"""
HELPERS = """
from shop.models import Customer, Order

def load_order(pk: int) -> Order:
    return Order.objects.get(pk=pk)

def newest():
    return Customer.objects.last()

class Basket:
    owner: Customer

    def __init__(self, order: Order):
        self.order = order
"""


def scan(code: str, *, path: str = "shop/views.py") -> FileScan:
    files = {
        "shop/__init__.py": "",
        "shop/apps.py": "",
        "shop/models.py": MODELS,
        "shop/managers.py": MANAGERS,
        "shop/helpers.py": HELPERS,
        path: code,
    }
    project = Project({name: source.encode() for name, source in files.items()})
    index = ModelIndex(project)
    tables = {
        model.table: Table({f.column: Column() for f in model.fields.values() if f.column})
        for model in index.models.values()
        if not model.abstract
    }
    return PythonScanner(project, index, Database(tables)).scan(path)


def label(reference: Reference) -> str:
    if reference.table == ANY_TABLE:
        name = f"?.{reference.field}"
    else:
        name = (reference.model or reference.table).rpartition(".")[2]
        name += (
            f".{reference.field or reference.column}" if reference.field or reference.column else ""
        )
    return name + ("?" if reference.confidence is Confidence.LOW else "")


HEADER = (
    "from django.db.models import Count, F, OuterRef, Q, Subquery, Sum\n"
    "from shop.helpers import Basket, load_order, newest\n"
    "from shop.models import Customer, Invoice, Order, OrderLine, Tag\n"
)

EXAMPLES = {
    "queries on unknown values": """
def show(qs, name):
    qs.filter(total=1)  #: ?.total?
    qs.order_by("-total", "nothing")  #: ?.total?
    qs.create(status=1)  #: ?.status?
    F("total")  #: ?.total?
    qs.first().get_status_display()  #: ?.status?
class View:
    def get(self):
        return super().get_queryset().filter(total=1)  #: ?.total?
""",
    "plural names that are queried": """
def show(customers):
    customers.filter(email="x")  #: Customer.email?
""",
    "chains after values": """
Order.objects.values("status").filter(total=1)  #: Order Order.status Order.total
Order.objects.values_list("status").order_by("total")  #: Order Order.status Order.total
Order.objects.values("status").annotate(n=Sum("total"))  #: Order Order.status Order.total
Order.objects.values("total").first()["total"]  #: Order Order.total
for row in Order.objects.values("total"):  #: Order Order.total
    row.get("total")  #: Order.total
""",
    "splat arguments": """
def show(o: Order, os: list[Order]):  #: Order
    print(*[z.total for z in os])  #: Order.total
    print(**{"a": o.status})  #: Order.status
    Order.objects.filter(**{"total": o.status})  #: Order Order.total Order.status
    print(*Order.objects.filter(total=1))  #: Order Order.total
""",
    "computed field names": """
COLUMNS = ["total", "status"]  #: Order.total Order.status
Order.objects.values(*COLUMNS)  #: Order
def show(name, flag, d):
    Order.objects.order_by(name)  #: Order !
    Order.objects.only(f"{name}total")  #: Order !
    Order.objects.values("total" if flag else "status")  #: Order Order.total Order.status
    Order(**d)  #: Order !
    Order.objects.filter(Q(**d))  #: Order !
""",
    "sql built with percent": """
def show(cursor, table, o: Order):  #: Order
    cursor.execute("SELECT total FROM %s" % table)  #: !
    cursor.execute("SELECT %s FROM shop_order" % table)  #: Order? !
    cursor.execute(f"SELECT total FROM shop_order WHERE id = {o.status}")  #: Order? Order.id? Order.total? Order.status !
""",
    "generator as the only argument": """
def show(os: list[Order]):  #: Order
    sum(q.total for q in os)  #: Order.total
""",
    "cursor with an unusual name": """
def show(connection, sql):
    with connection.cursor() as c:
        c.execute(sql)  #: !
""",
    "field from _meta": """
Order._meta.get_field("total")  #: Order Order.total
""",
    "fieldset titles are not fields": """
class TagAdmin(ModelAdmin):
    model = Tag  #: Tag
    fieldsets = [("label", {"description": "label", "fields": ["label"]})]  #: Tag.label
    extra_kwargs = {}
class OtherAdmin(ModelAdmin):
    model = Tag  #: Tag
    fieldsets = [("label", {"fields": []})]
""",
    "serializers that extend others": """
class Small(ModelSerializer):
    buyer = CharField(source="customer.email")  #: Order.customer Customer.email
    class Meta:
        model = Order  #: Order
        fields = ["total"]  #: Order.total
class Big(Small):
    class Meta(Small.Meta):
        fields = Small.Meta.fields + ["status"]  #: Order.status
""",
    "filter keywords": """
Order.objects.filter(total=1)  #: Order Order.total
Order.objects.exclude(status__in=[], total__gt=2)  #: Order Order.status Order.total
Order.objects.get(pk=1)  #: Order
order.filter(1)
""",
    "unknown lookup": """
Order.objects.filter(missing=1)  #: Order !
Order.objects.filter(**options)  #: Order !
""",
    "multi-line call": """
Order.objects.filter(  #: Order
    total=1,  #: Order.total
    status="email",  #: Order.status
)
""",
    "traversal": """
Order.objects.filter(customer__email="x")  #: Order Order.customer Customer.email
Order.objects.filter(customer__referrer__name="x")  #: Order Order.customer Customer.referrer Customer.name
Customer.objects.filter(orders__total=1)  #: Customer Order.customer Order.total
Customer.objects.filter(orders__lines__price_amount=1)  #: Customer Order.customer OrderLine.order OrderLine.price_amount
Order.objects.filter(customer_id=1)  #: Order Order.customer
Order.objects.filter(invoice__number=1)  #: Order Invoice.order Invoice.number
""",
    "field names as strings": """
Order.objects.values("total")  #: Order Order.total
Order.objects.values_list("total", "customer__name")  #: Order Order.total Order.customer Customer.name
Order.objects.order_by("-total", "?")  #: Order Order.total
Order.objects.only("status").defer("total")  #: Order Order.status Order.total
Order.objects.select_related("customer")  #: Order Order.customer
Order.objects.prefetch_related("lines__order")  #: Order OrderLine.order
Order.objects.get("total")  #: Order
""",
    "writes": """
Order.objects.create(total=1, status="x")  #: Order Order.total Order.status
Order.objects.filter(pk=1).update(total=2)  #: Order Order.total
Order(total=3)  #: Order Order.total
Order.objects.update_or_create(pk=1, defaults={"total": 1})  #: Order Order.total
Order.objects.bulk_update([], ["status"])  #: Order Order.status
""",
    "F and Q inside a query": """
Order.objects.filter(Q(total=1) | ~Q(status="x"))  #: Order Order.total Order.status
Order.objects.update(total=F("total") + 1)  #: Order Order.total
Order.objects.annotate(n=Count("lines")).filter(n=2)  #: Order OrderLine.order
Order.objects.annotate(s=Sum("lines__price_amount"))  #: Order OrderLine.order OrderLine.price_amount
Order.objects.annotate(n=Count("lines")).order_by("n")  #: Order OrderLine.order
""",
    "Q outside a query": """
paid = Q(total=1)  #: Order.total?
odd = Q(nothing=1)  #: !
""",
    "subqueries": """
inner = Order.objects.annotate(  #: Order
    x=Subquery(
        Invoice.objects.filter(  #: Invoice
            order=OuterRef("total"),  #: Invoice.order Order.total
        ).values("number")  #: Invoice.number
    )
)
""",
    "instances from queries": """
order = Order.objects.get(pk=1)  #: Order
order.total  #: Order.total
order.status = "x"  #: Order.status
order.customer.email  #: Order.customer Customer.email
order.customer_id  #: Order.customer
order.nothing
order.save(update_fields=["status"])  #: Order Order.status
""",
    "first last and create": """
Order.objects.first().total  #: Order Order.total
a, made = Order.objects.get_or_create(total=1)  #: Order Order.total
a.status  #: Order.status
made.status  #: ?.status?
""",
    "loops": """
for x in Order.objects.all():  #: Order
    x.total  #: Order.total
[y.status for y in Order.objects.filter()]  #: Order Order.status
for i, z in enumerate(Order.objects.all()):  #: Order
    z.total  #: Order.total
for w in [1, 2]:
    w.real
""",
    "slices and indexes": """
Order.objects.all()[0].total  #: Order Order.total
Order.objects.all()[:5][0].total  #: Order Order.total
list(Order.objects.all())[0].total  #: Order Order.total
""",
    "related managers": """
c = Customer.objects.get()  #: Customer
c.orders.filter(total=1)  #: Order.customer Order.total
c.orders.first().status  #: Order Order.customer Order.status
for o in c.orders.all():  #: Order.customer
    o.tags.filter(label="x")  #: Order.tags Tag.label
o.invoice.number  #: Invoice.order Invoice.number
""",
    "annotated parameters": """
def show(o: Order, c: "Customer", many: list[Order], maybe: Order | None):  #: Order Customer
    o.total  #: Order.total
    c.email  #: Customer.email
    many[0].total  #: Order.total
    maybe.status  #: Order.status
""",
    "other annotations": """
from collections.abc import Iterable, Mapping
from typing import Optional
from django.db.models import QuerySet
def show(a: Optional[Order], b: Iterable[Order], q: QuerySet[Order], m: Mapping[str, Order]):  #: Order
    a.total  #: Order.total
    for x in b:
        x.total  #: Order.total
    q.filter(status=1)  #: Order.status
    for v in m.values():
        v.total  #: Order.total
""",
    "annotated with something else": """
def show(order: int, customer: Basket):
    order.total
    customer.email
    customer.order.total  #: Order.total
    customer.owner.email  #: Customer.email
""",
    "guesses from names": """
def show(order, customers, total):
    order.total  #: Order.total?
    order.nothing
    order.email  #: ?.email?
    for c in customers:
        c.email  #: Customer.email?
    total.real
""",
    "unknown values": """
def show(thing):
    thing.total  #: ?.total?
    thing.nothing
    thing.total()
""",
    "function results": """
load_order(1).total  #: Order.total
newest().email  #: Customer.email
Basket(None).order.status  #: Order.status
""",
    "model methods": """
def show(o: Order):  #: Order
    o.buyer.email  #: Customer.email
    o.first_line().price_amount  #: OrderLine.price_amount
    o.get_status_display()  #: Order.status
    o.age()
""",
    "custom querysets": """
Order.objects.paid().filter(total=1)  #: Order Order.total
Order.objects.paid().first().total  #: Order Order.total
""",
    "composite fields": """
def show(line: OrderLine):  #: OrderLine
    line.price  #: OrderLine.price OrderLine.price_amount OrderLine.price_currency
""",
    "dynamic attributes": """
def show(o: Order, name):  #: Order
    getattr(o, "total")  #: Order.total
    setattr(o, "status", 1)  #: Order.status
    getattr(o, name)  #: !
    getattr(name, "total")  #: ?.total?
""",
    "rows": """
for row in Order.objects.values("total"):  #: Order Order.total
    row["total"]  #: Order.total
    row["other"]
""",
    "branches": """
def show(flag, o: Order, c: Customer):  #: Order Customer
    x = o
    if flag:
        x = c
    x.total  #: Order.total
    x.email  #: Customer.email
""",
    "isinstance": """
def show(x):
    if isinstance(x, Order):  #: Order
        x.total  #: Order.total
""",
    "rebinding": """
x = Order.objects.get()  #: Order
x = 5
x.total  #: ?.total?
""",
    "class references": """
isinstance(1, Order)  #: Order
def f() -> Order: ...  #: Order
class Order2: pass
Order2.objects.filter(total=1)
""",
    "shortcuts": """
from django.shortcuts import get_object_or_404
get_object_or_404(Order, total=1).status  #: Order Order.total Order.status
""",
    "get_model": """
from django.apps import apps
Old = apps.get_model("shop", "Order")  #: Order
Old.objects.filter(total=1)  #: Order Order.total
Other = apps.get_model("shop", "Nope")
""",
    "forms and serializers": """
class OrderForm(ModelForm):
    status = CharField()  #: Order.status
    other = CharField()

    class Meta:
        model = Order  #: Order
        fields = ["total", "unknown"]  #: Order.total
        widgets = {"status": 1}  #: Order.status

    def get_x(self, obj):
        return obj.total  #: Order.total
""",
    "plain class with fields": """
class Thing:
    total = 1
    fields = ["total"]
""",
    "admin": """
from django.contrib import admin
@admin.register(Order)  #: Order
class OrderAdmin(admin.ModelAdmin):
    list_display = ["total", "shown"]  #: Order.total
    search_fields = ["^customer__email"]  #: Order.customer Customer.email
    fieldsets = [(None, {"fields": ("status",)})]  #: Order.status
""",
    "admin registered below": """
from django.contrib import admin
class TagAdmin(admin.ModelAdmin):
    list_display = ["label"]  #: Tag.label
admin.site.register(Tag, TagAdmin)  #: Tag
""",
    "raw SQL": """
cursor.execute("SELECT total FROM shop_order")  #: Order Order.total
cursor.execute("SELECT invoice_no FROM shop_invoice WHERE order_id = %s", [1])  #: Invoice Invoice.number Invoice.order
runner.execute("anything at all")
Order.objects.raw("SELECT status FROM shop_order")  #: Order Order.status
""",
    "SQL in variables": """
def run(cursor):
    sql = "SELECT total FROM shop_order"  #: Order Order.total
    cursor.execute(sql)
def other(cursor, sql):
    cursor.execute(sql)  #: !
""",
    "multi-line SQL": '''
cursor.execute("""
    SELECT total,  --: Order.total
           status  --: Order.status
    FROM shop_order  --: Order
""")
''',
    "dynamic SQL": """
cursor.execute(f"SELECT total FROM shop_order WHERE status = {x}")  #: Order? Order.total? Order.status? !
cursor.execute("SELECT total FROM " + table)  #: !
""",
    "psycopg composition": """
from psycopg2.sql import SQL
q = SQL("SELECT total FROM shop_order WHERE {cond}").format(cond=c)  #: Order? Order.total? !
""",
    "prose that looks like SQL": """
message = "Select an item from the list"
other = "Update your order"
""",
    "comments and docstrings": '''
def f():
    """Order.total is documented here."""
    # Order.objects.filter(total=1)
''',
}  # fmt: skip


def expected(code: str) -> dict[int, tuple[set[str], int]]:
    found = {}
    for number, row in enumerate(code.split("\n"), 1):
        marker = re.search(r"(?:#|--): (.*)$", row)
        if marker is not None:
            names = marker[1].split()
            found[number] = ({n for n in names if n != "!"}, int("!" in names))
    return found


@pytest.mark.parametrize("name", EXAMPLES)
def test_example(name: str) -> None:
    code = HEADER + EXAMPLES[name]
    result = scan(code)
    skipped = HEADER.count("\n")
    actual: dict[int, tuple[set[str], int]] = {}
    for reference in result.references:
        if reference.location.line > skipped:
            actual.setdefault(reference.location.line, (set(), 0))[0].add(label(reference))
    for problem in result.unresolved:
        names, _ = actual.get(problem.location.line, (set(), 0))
        actual[problem.location.line] = (names, 1)
    assert actual == expected(code)


@pytest.mark.parametrize(
    ("code", "access"),
    [
        ("Order.objects.filter(total=1)", Access.READ),
        ("Order.objects.create(total=1)", Access.WRITE),
        ("Order.objects.update(total=1)", Access.WRITE),
        ("Order(total=1)", Access.WRITE),
        ("Order.objects.get().total", Access.READ),
        ("Order.objects.get().total = 1", Access.WRITE),
        ("Order.objects.get().total += 1", Access.WRITE),
        ("Order.objects.values('total')", Access.READ),
    ],
)
def test_access(code: str, access: Access) -> None:
    found = [r.access for r in scan(HEADER + code).references if r.field == "total"]
    assert found == [access]


@pytest.mark.parametrize(
    ("code", "confidence"),
    [
        ("Order.objects.filter(total=1)", Confidence.HIGH),
        ("Order.objects.get().total", Confidence.HIGH),
        ("o = Order.objects.get()\no.total", Confidence.MEDIUM),
        ("def f(o: Order): o.total", Confidence.MEDIUM),
        ("def f(order): order.total", Confidence.LOW),
        ("def f(x): x.total", Confidence.LOW),
        ("cursor.execute('SELECT total FROM shop_order')", Confidence.HIGH),
        ("cursor.execute(f'SELECT total FROM shop_order LIMIT {n}')", Confidence.LOW),
    ],
)
def test_confidence(code: str, confidence: Confidence) -> None:
    found = [r.confidence for r in scan(HEADER + code).references if r.field == "total"]
    assert found == [confidence]


def test_model_file_defines_fields_on_their_own_table() -> None:
    result = scan(MODELS, path="shop/models.py")
    defined = {
        (r.table, r.field) for r in result.references if r.access is Access.DEFINE and r.field
    }
    assert ("shop_order", "created") in defined
    assert ("shop_invoice", "number") in defined
    assert ("shop_customer", "created") not in defined


def test_method_on_abstract_model_counts_for_its_children() -> None:
    result = scan(MODELS, path="shop/models.py")
    [reference] = [r for r in result.references if r.symbol == "Stamped.age"]
    assert (reference.table, reference.field) == ("shop_order", "created")


def test_imports_count_as_uses_of_the_model() -> None:
    result = scan("from shop.models import (\n    Customer,\n    Order as O,\n)\nimport os\n")
    assert [(label(r), r.location.line) for r in result.references] == [
        ("Customer", 2),
        ("Order", 3),
    ]


@pytest.mark.parametrize(
    "imports",
    [
        "from shop.models import Order",
        "from shop import models\nOrder = models.Order",
        "import shop.models\nOrder = shop.models.Order",
        "from .models import Order",
        "from shop.api import Order",
        "from shop.everything import *",
        "try:\n    from shop.models import Order\nexcept ImportError:\n    pass",
        "def f():\n    pass\nfrom shop.models import Order as O\nOrder = O",
    ],
)
def test_import_styles(imports: str) -> None:
    files = {
        "shop/__init__.py": "",
        "shop/models.py": MODELS,
        "shop/managers.py": MANAGERS,
        "shop/api.py": "from .models import Order",
        "shop/everything.py": "from shop.api import *",
        "shop/v.py": f"{imports}\nOrder.objects.filter(total=1)\n",
    }
    project = Project({name: source.encode() for name, source in files.items()})
    result = PythonScanner(project, ModelIndex(project), Database()).scan("shop/v.py")
    assert "total" in {r.field for r in result.references}


def test_same_name_from_another_package_is_not_the_model() -> None:
    result = scan("from other.lib import Order\nOrder.objects.filter(total=1)\n")
    assert result.references == []


def test_symbol_names_the_enclosing_function() -> None:
    code = (
        "from shop.models import Order\nclass V:\n    def get(self):\n        Order.objects.all()\n"
    )
    assert [r.symbol for r in scan(code).references] == [None, "V.get"]


def test_recursive_functions_do_not_hang() -> None:
    code = "def f(): return g()\ndef g(): return f()\nf().total\nx = x\nx.total\n"
    assert len(scan(code).references) == 2


def test_syntax_error_does_not_hide_the_rest() -> None:
    code = "from shop.models import Order\nprint 'x'\nOrder.objects.filter(total=1)\ndef broken(:\n"
    assert "total" in {r.field for r in scan(code).references}


def scan_all(files: dict[str, str], order: list[str]) -> dict[str, FileScan]:
    base = {"shop/__init__.py": "", "shop/models.py": MODELS, "shop/managers.py": MANAGERS}
    project = Project({name: source.encode() for name, source in {**base, **files}.items()})
    scanner = PythonScanner(project, ModelIndex(project), Database())
    return {path: scanner.scan(path) for path in order}


FIXTURES = """
import pytest
from shop.models import Customer, Order

@pytest.fixture
def buyer():
    return Customer.objects.create(name="x")

@pytest.fixture(scope="module")
def open_thing():
    yield Order.objects.get()

@pytest.fixture
def make_thing(buyer):
    def make(total=1):
        thing = Order.objects.create(total=total)
        return thing
    return make

@pytest.fixture
def thing(make_thing):
    return make_thing()
"""


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("def test_a(buyer):\n    buyer.email\n", ("shop_customer", "email")),
        ("def test_a(open_thing):\n    open_thing.total\n", ("shop_order", "total")),
        ("def test_a(thing):\n    thing.total\n", ("shop_order", "total")),
        ("def test_a(make_thing):\n    make_thing().total\n", ("shop_order", "total")),
    ],
)
def test_pytest_fixtures_give_arguments_a_type(code: str, expected: tuple[str, str]) -> None:
    files = {"tests/conftest.py": FIXTURES, "tests/a/test_x.py": code}
    found = scan_all(files, ["tests/a/test_x.py"])["tests/a/test_x.py"].references
    assert [(r.table, r.column, r.confidence) for r in found] == [(*expected, Confidence.MEDIUM)]


def test_fixtures_only_apply_to_tests_and_the_nearest_one_wins() -> None:
    near = "import pytest\n@pytest.fixture\ndef buyer():\n    return object()\n"
    files = {
        "tests/conftest.py": FIXTURES,
        "tests/a/conftest.py": near,
        "tests/a/test_x.py": "def test_a(buyer):\n    buyer.email\n",
        "tests/b/helpers.py": "def helper(buyer):\n    buyer.email\n",
    }
    paths = ["tests/a/test_x.py", "tests/b/helpers.py"]
    for result in scan_all(files, paths).values():
        assert {r.confidence for r in result.references} == {Confidence.LOW}


def test_result_does_not_depend_on_scan_order() -> None:
    files = {
        "lib.py": "from shop.models import Order\ndef a(n):\n    if n: return b(n)\n"
        "    return Order.objects.get()\ndef b(n):\n    return a(n)\n",
        "x.py": "from lib import a\na(1).total\n",
        "y.py": "from lib import b\nb(1).total\n",
    }
    assert scan_all(files, ["x.py", "y.py"]) == scan_all(files, ["y.py", "x.py"])


def test_naming_an_abstract_model_uses_no_table() -> None:
    result = scan("from shop.models import Stamped\ndef f(x: Stamped):\n    return x.created\n")
    assert {(r.table, r.column) for r in result.references} == {("shop_order", "created")}


def test_sql_that_starts_on_the_line_after_the_quotes_keeps_its_lines() -> None:
    code = 'cursor.execute("""\\\nSELECT id,\n  total\nFROM shop_order""")\n'
    found = {(r.column, r.location.line) for r in scan(code).references if r.column}
    assert found == {("id", 2), ("total", 3)}


def project_scan(files: dict[str, str], path: str) -> FileScan:
    project = Project({name: source.encode() for name, source in files.items()})
    return PythonScanner(project, ModelIndex(project), Database()).scan(path)


def test_table_and_column_names_can_be_imported_constants() -> None:
    models = (
        "from django.db import models\nfrom a.const import TABLE, COLUMN, missing\n"
        "class A(models.Model):\n    x = models.TextField(db_column=COLUMN)\n"
        "    y = models.TextField(db_column=missing())\n"
        "    class Meta:\n        db_table = TABLE\n"
    )
    files = {
        "a/__init__.py": "",
        "a/const.py": "TABLE = 'real'\nCOLUMN = 'real_x'\n",
        "a/models.py": models,
        "a/v.py": "from a.models import A\nA.objects.filter(x=1, y=2)\n",
    }
    found = {r.column: (r.table, r.confidence) for r in project_scan(files, "a/v.py").references}
    assert found["real_x"] == ("real", Confidence.HIGH)
    assert found["y"] == ("real", Confidence.LOW)


def test_abstract_field_is_not_reported_on_a_table_that_inherits_it_from_a_parent() -> None:
    models = (
        "from django.db import models\nclass Base(models.Model):\n    note = models.TextField()\n"
        "    class Meta:\n        abstract = True\n    def f(self):\n        return self.note\n"
        "class Page(Base):\n    pass\nclass Blog(Page):\n    pass\n"
        "class Plain(Base):\n    note = None\n"
    )
    found = project_scan({"z/__init__.py": "", "z/models.py": models}, "z/models.py").references
    assert {r.table for r in found if r.column == "note"} == {"z_page"}


def test_queryset_methods_behind_a_from_queryset_base() -> None:
    managers = (
        "from django.db import models\nclass Q(models.QuerySet):\n    def paid(self):\n"
        "        return self.filter(status=1)\n"
        "class M(models.Manager.from_queryset(Q)):\n    pass\n"
    )
    models = (
        "from django.db import models\nfrom b.managers import M\nclass A(models.Model):\n"
        "    status = models.TextField()\n    objects = M()\n"
    )
    files = {"b/__init__.py": "", "b/managers.py": managers, "b/models.py": models}
    found = project_scan(files, "b/managers.py").references
    assert [(r.table, r.column) for r in found] == [("b_a", "status")]


def test_classmethod_constructor() -> None:
    models = (
        "from django.db import models\nclass A(models.Model):\n    x = models.TextField()\n"
        "    @classmethod\n    def make(cls, v):\n        return cls(x=v)\n"
    )
    found = project_scan({"c/__init__.py": "", "c/models.py": models}, "c/models.py").references
    assert (6, "x", Access.WRITE) in {(r.location.line, r.column, r.access) for r in found}


@pytest.mark.parametrize(
    "files",
    [
        {
            "x.py": "def f(order):\n    order.buyer.email\n",
            "y.py": "from shop.models import Order\ndef f(o: Order):\n    o.buyer.email\n",
        },
        {
            "lib.py": "from shop.models import Order\ndef f20(): return Order.objects.get()\n"
            + "".join(f"def f{n}(): return f{n + 1}()\n" for n in range(20)),
            "x.py": "from lib import f0\nf0().total\n",
            "y.py": "from lib import f10\nf10().total\n",
        },
        {
            "lib.py": "from shop.models import Order\ndef a(n):\n    customer = b(n)\n"
            "    return customer\ndef b(n):\n    if n:\n        return a(n)\n"
            "    return Order.objects.get()\n",
            "x.py": "from lib import a\na(1).total\na(1).email\n",
            "y.py": "from lib import b\nb(1).total\nb(1).email\n",
        },
    ],
    ids=["certainty", "depth", "recursion"],
)
def test_earlier_questions_do_not_change_an_answer(files: dict[str, str]) -> None:
    assert scan_all(files, ["x.py", "y.py"]) == scan_all(files, ["y.py", "x.py"])


def test_very_long_expressions_are_scanned() -> None:
    files = {"long.py": "from shop.models import Order\nOrder().total" + " + 1" * 1500 + "\n"}
    base = {"shop/__init__.py": "", "shop/models.py": MODELS, "shop/managers.py": MANAGERS}
    encoded = {name: source.encode() for name, source in {**base, **files}.items()}
    result = scan_project(encoded, Database(), ["long.py"])
    assert "total" in {r.field for r in result.references}
