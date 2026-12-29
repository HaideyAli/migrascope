"""A scan that reuses saved results must find exactly what a fresh scan finds."""

import pickle
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from migrascope.analysis.engine import compare
from migrascope.config import Config
from migrascope.scanners.cache import ScanCache
from migrascope.scanners.scan import ProjectScan, scan_project
from migrascope.schema.registry import Registry

NESTED = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = []
    operations = [migrations.CreateModel('Part', fields=[
        ('id', models.AutoField(primary_key=True)), ('size', models.IntegerField())])]
"""
INITIAL = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = []
    operations = [
        migrations.CreateModel('Customer', fields=[
            ('id', models.AutoField(primary_key=True)),
            ('email', models.EmailField()),
            ('created', models.DateTimeField()),
        ]),
        migrations.CreateModel('Order', fields=[
            ('id', models.AutoField(primary_key=True)),
            ('customer', models.ForeignKey('shop.Customer', models.CASCADE)),
            ('total', models.IntegerField()),
            ('created', models.DateTimeField()),
        ]),
    ]
"""
CHANGE = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [('shop', '0001_initial')]
    operations = [migrations.{}]
"""
# Every way one file can depend on another: base classes, managers, constants, return values,
# star imports, re-exports, fixtures, admin classes, names of variables and the schema.
PROJECT = {
    "shop/__init__.py": "",
    "shop/base.py": """from django.db import models

class Stamped(models.Model):
    created = models.DateTimeField()

    class Meta:
        abstract = True

    def age(self):
        return self.created
""",
    "shop/managers.py": """from django.db import models

class OrderQuerySet(models.QuerySet):
    def large(self):
        return self.filter(total__gt=100)
""",
    "shop/models.py": """from django.db import models
from shop.base import Stamped
from shop.managers import OrderQuerySet

class Customer(Stamped):
    email = models.EmailField()

class Order(Stamped):
    customer = models.ForeignKey(Customer, models.CASCADE, related_name="orders")
    total = models.IntegerField()
    objects = OrderQuerySet.as_manager()

    @property
    def buyer(self):
        return self.customer
""",
    "shop/names.py": "FIELDS = ['email', 'created']\nQUERY = 'SELECT total FROM shop_order'\n",
    "shop/api.py": "from shop.models import *\nfrom shop.models import Order as Purchase\n",
    "shop/lookup.py": """from shop.api import Purchase

def latest():
    return Purchase.objects.large().first()

def owner(order):
    return latest().buyer
""",
    "shop/views.py": """from shop import names
from shop.lookup import latest, owner
from shop.names import FIELDS, QUERY

def show(request, cursor, customer):
    order = latest()
    cursor.execute(QUERY)
    cursor.execute(names.QUERY)
    print(order.total, order.buyer.email, owner(order).email, customer.email)
    return order.customer.orders.values(*FIELDS)
""",
    "shop/admin.py": """from django.contrib import admin
from shop.api import Purchase

class OrderAdmin(admin.ModelAdmin):
    list_display = ["total", "created"]

admin.site.register(Purchase, OrderAdmin)
""",
    "shop/report.sql": "SELECT total, email FROM shop_order, shop_customer;\n",
    "shop/migrations/__init__.py": "",
    "shop/migrations/0001_initial.py": INITIAL,
    # An app inside another one, which names itself in apps.py.
    "shop/parts/__init__.py": "",
    "shop/parts/apps.py": "from django.apps import AppConfig\n"
    "class Config(AppConfig):\n    name = 'shop.parts'\n    label = 'parts'\n",
    "shop/parts/models.py": """from shop.canvas import Canvas as Base
from django.db import models

class Part(Base):
    size = models.IntegerField()
""",
    "shop/canvas.py": "from django.db import models\n"
    "class Canvas(models.Model):\n    class Meta:\n        abstract = True\n",
    "shop/parts/use.py": "from shop.parts.models import Part\nPart.objects.filter(size=1)\n",
    "shop/parts/migrations/__init__.py": "",
    "shop/parts/migrations/0001_initial.py": NESTED,
    "shop/all.sql": "SELECT p FROM (SELECT * FROM shop_order JOIN shop_customer ON true)"
    " AS t (p, q, r, s, u, v, w);\n",
    "tests/conftest.py": """import pytest
from shop.models import Order

@pytest.fixture
def paid():
    return Order.objects.get(total=1)
""",
    "tests/test_shop.py": "def test_paid(paid):\n    assert paid.total and paid.customer.email\n",
}
CHANGES = [
    "DeleteModel('Part')",
    "RenameField('customer', 'email', 'contact')",
    "RemoveField('order', 'total')",
    "DeleteModel('Order')",
    "AddField('order', 'note', models.TextField())",
    "RunSQL('ALTER TABLE shop_order DROP COLUMN total')",
]
WORDS = ["total", "email", "created", "Order", "Customer", "Purchase", "customer", "latest"]

type Files = dict[str, bytes]


def scan(files: Files, cache: ScanCache | None = None) -> ProjectScan:
    return scan_project(files, Registry(files, cache).snapshot().database, cache=cache)


def encode(files: dict[str, str]) -> Files:
    return {path: source.encode() for path, source in files.items()}


@st.composite
def edits(draw: st.DrawFn) -> list[tuple[str, int, int, str]]:
    kinds = st.sampled_from(
        ["line", "word", "delete", "move", "copy", "restore", "migrate", "swap"]
    )
    number = st.integers(0, 30)
    return draw(st.lists(st.tuples(kinds, number, number, st.sampled_from(WORDS)), max_size=6))


def apply(files: Files, edit: tuple[str, int, int, str]) -> None:
    kind, first, second, word = edit
    path = sorted(files)[first % len(files)]
    lines = files[path].split(b"\n")
    match kind:
        case "line":
            del lines[second % len(lines)]
            files[path] = b"\n".join(lines)
        case "word":
            old = WORDS[second % len(WORDS)].encode()
            files[path] = files[path].replace(old, word.encode(), 1 + first % 3)
        case "delete" if len(files) > 3:
            del files[path]
        case "move":
            files[path.replace("/", "/new_", 1)] = files.pop(path)
        case "copy":
            files[sorted(files)[second % len(files)]] = files[path]
        case "restore":
            original = sorted(PROJECT)[first % len(PROJECT)]
            files[original] = PROJECT[original].encode()
        case "migrate":
            change = CHANGE.format(CHANGES[second % len(CHANGES)])
            folder = "shop/parts" if "Part" in change else "shop"
            change = change.replace("'shop', '0001", f"'{folder.rpartition('/')[2]}', '0001")
            files[f"{folder}/migrations/0002_change.py"] = change.encode()
        case "swap" if len(lines) > 1:
            here = second % (len(lines) - 1)
            lines[here : here + 2] = reversed(lines[here : here + 2])
            files[path] = b"\n".join(lines)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(edits())
def test_a_cached_scan_equals_a_fresh_one_after_any_edits(steps: list[tuple[str, int, int, str]]):
    files = encode(PROJECT)
    cache = ScanCache()
    scan(files, cache)
    for step in steps:
        before = dict(files)
        apply(files, step)
        assert scan(files, cache) == scan(files), step
        cached = compare(before, files, Config(), cache)
        assert cached == compare(before, files, Config()), step


# Each of these changes the result of a file that did not change itself.
@pytest.mark.parametrize(
    ("path", "old", "new", "affected"),
    [
        ("shop/base.py", "created = models.DateTimeField()", "", "shop/admin.py"),
        ("shop/models.py", 'related_name="orders"', 'related_name="buys"', "shop/views.py"),
        ("shop/models.py", "as_manager()", "as_manager\n", "shop/lookup.py"),
        ("shop/managers.py", "def large", "def huge", "shop/lookup.py"),
        ("shop/names.py", "'email', 'created'", "'created'", "shop/views.py"),
        ("shop/api.py", "Order as Purchase", "Customer as Purchase", "shop/admin.py"),
        ("shop/lookup.py", "latest().buyer", "None", "shop/views.py"),
        ("tests/conftest.py", "def paid", "def unpaid", "tests/test_shop.py"),
        ("shop/migrations/0001_initial.py", "'email'", "'mail'", "shop/report.sql"),
    ],
)
def test_a_change_reaches_the_files_that_depend_on_it(path: str, old: str, new: str, affected: str):
    files = encode(PROJECT)
    cache = ScanCache()
    before = scan(files, cache)
    assert old in PROJECT[path]
    files[path] = PROJECT[path].replace(old, new).encode()
    after = scan(files, cache)

    def found(result: ProjectScan) -> list[object]:
        everything = [*result.references, *result.unresolved, *result.uses]
        return [item for item in everything if item.location.file == affected]

    assert found(after) != found(before)
    assert after == scan(files)


MODEL = "from django.db import models\nclass {}(models.Model):\n    {}\n"


# The file that is scanned, and another file before and after a change. Nothing else connects
# the two, so each case fails if one kind of lookup is not recorded.
@pytest.mark.parametrize(
    ("source", "other", "before", "after"),
    [
        pytest.param(
            "from shop.thing import Thing\nThing\n",
            "shop/root.py",
            "class Root:\n    pass\n",
            MODEL.format("Root", "x = models.TextField()"),
            id="a class becomes a model",
        ),
        pytest.param(
            "from shop.kept import Kept\nrow = Kept.objects.pick()\nrow.label\n",
            "shop/basis.py",
            "from django.db import models\nfrom shop.sets import One, Two\n"
            "class Basis(models.Model):\n    label = models.TextField()\n"
            "    objects = One.as_manager()\n    class Meta:\n        abstract = True\n",
            "from django.db import models\nfrom shop.sets import One, Two\n"
            "class Basis(models.Model):\n    label = models.TextField()\n"
            "    objects = Two.as_manager()\n    class Meta:\n        abstract = True\n",
            id="a model gets another manager",
        ),
        pytest.param(
            PROJECT["shop/base.py"].replace("Stamped", "Dated"),
            "shop/late.py",
            "",
            "from shop.scanned import Dated\nclass Late(Dated):\n    pass\n",
            id="an abstract model gets another child",
        ),
        pytest.param(
            "def test_it(gadget):\n    gadget.total\n",
            "conftest.py",
            "",
            "import pytest\nfrom shop.models import Order\n"
            "@pytest.fixture\ndef gadget():\n    return Order.objects.get()\n",
            id="a fixture appears",
        ),
        pytest.param(
            "def show(invoice):\n    return invoice.total\n",
            "shop/late.py",
            "",
            MODEL.format("Invoice", "total = models.IntegerField()"),
            id="a variable is named like a new model",
        ),
        pytest.param(
            "def show(thing):\n    return thing.colour\n",
            "shop/late.py",
            "",
            MODEL.format("Paint", "colour = models.TextField()"),
            id="a name becomes a field",
        ),
        pytest.param(
            "def show(thing):\n    return thing.customer_id\n",
            "shop/late.py",
            "",
            MODEL.format("Paint", "customer_id = models.TextField()"),
            id="a relation's column becomes a field",
        ),
    ],
)
def test_a_lookup_is_recorded(source: str, other: str, before: str, after: str):
    extra = {
        "shop/thing.py": "from shop.root import Root\nclass Thing(Root):\n    pass\n",
        "shop/kept.py": "from shop.basis import Basis\nclass Kept(Basis):\n    pass\n",
        "shop/sets.py": "from django.db import models\n"
        "class One(models.QuerySet):\n    def pick(self):\n        return self.first()\n"
        "class Two(models.QuerySet):\n    def other(self):\n        return 1\n",
    }
    files = encode({**PROJECT, **extra, "shop/scanned.py": source, other: before})
    cache = ScanCache()
    first = scan(files, cache)
    files[other] = after.encode()
    second = scan(files, cache)
    assert second == scan(files)

    def found(result: ProjectScan) -> list[object]:
        everything = [*result.references, *result.unresolved, *result.uses]
        return [item for item in everything if item.location.file == "shop/scanned.py"]

    assert found(first) != found(second)


def test_the_order_of_columns_matters():
    files = encode(PROJECT)
    cache = ScanCache()
    first = scan(files, cache)
    path = "shop/migrations/0001_initial.py"
    key = b"            ('id', models.AutoField(primary_key=True)),\n"
    total = b"            ('total', models.IntegerField()),\n"
    assert total in files[path]
    files[path] = files[path].replace(total, b"").replace(key, total + key)
    assert scan(files, cache) == scan(files) != first


@pytest.mark.parametrize("lost", ["shop/parts/apps.py", "shop/parts/migrations/__init__.py"])
def test_where_an_app_begins_decides_what_a_removed_model_was_called(lost: str):
    base = {path: source for path, source in PROJECT.items() if path != "shop/parts/apps.py"}
    if lost.endswith("apps.py"):
        base[lost] = PROJECT[lost]
    base["shop/parts/models.py"] += "    class Meta:\n        app_label = 'shop'\n"
    del base["shop/parts/migrations/0001_initial.py"]
    created = "migrations.CreateModel('Part', fields=[('size', models.IntegerField())]),"
    first = "shop/migrations/0001_initial.py"
    base[first] = base[first].replace("operations = [", f"operations = [{created}")
    base["shop/parts/again.py"] = base["shop/parts/use.py"]
    head = base | {"shop/parts/models.py": ""}
    head["shop/migrations/0002_change.py"] = CHANGE.format("DeleteModel('Part')")
    later = {path: source for path, source in head.items() if path != lost}
    cache = ScanCache()
    compare(encode(base), encode(head), Config(), cache)
    fresh = compare(encode(base), encode(later), Config())
    assert compare(encode(base), encode(later), Config(), cache) == fresh
    assert fresh.verdict == "breaking"


def test_a_new_module_can_give_meaning_to_an_import():
    files = encode(PROJECT)
    api = files.pop("shop/api.py")
    cache = ScanCache()
    scan(files, cache)
    files["shop/api.py"] = api
    assert scan(files, cache) == scan(files)


def test_freeing_memory_during_a_scan_does_not_change_it(monkeypatch: pytest.MonkeyPatch):
    files = encode(PROJECT)
    expected = scan(files)
    monkeypatch.setattr("migrascope.scanners.scan._MAX_LOADED", 0)
    assert scan(files) == expected


def test_only_what_an_edit_can_affect_is_scanned_again():
    files = encode(PROJECT)
    cache = ScanCache()
    scan(files, cache)
    total = cache.scanned
    scan(files, cache)
    assert cache.scanned == total
    files["shop/report.sql"] += b"SELECT 1;\n"
    scan(files, cache)
    assert cache.scanned == total + 1


def test_saved_results_survive_a_round_trip(tmp_path: Path):
    files, path = encode(PROJECT), tmp_path / "deep" / "x.cache"
    cache = ScanCache()
    fresh = scan(files, cache)
    cache.save(path)
    loaded = ScanCache.load(path)
    assert scan(files, loaded) == fresh
    assert loaded.scanned == 0
    assert [p.name for p in path.parent.iterdir()] == ["x.cache"]


def test_facts_nothing_rests_on_any_more_are_removed(tmp_path: Path):
    files, path = encode(PROJECT), tmp_path / "x.cache"
    cache = ScanCache()
    for number in range(30):
        files["shop/names.py"] = f"FIELDS = ['email{number}']\nQUERY = ''\n".encode()
        files["shop/base.py"] += b"\n# more\n"
        scan(files, cache)
    before = len(cache.facts)
    cache.save(path)
    assert len(cache.facts) < before
    assert scan(files, ScanCache.load(path)) == scan(files)


class Harmful:
    def __reduce__(self):
        return print, ("code from the cache ran",)


@pytest.mark.parametrize(
    "content",
    [b"", b"not a cache", pickle.dumps(Harmful()), pickle.dumps((1, "other", [], [], []))],
)
def test_a_damaged_or_hostile_cache_is_ignored(
    tmp_path: Path, content: bytes, capsys: pytest.CaptureFixture[str]
):
    path = tmp_path / "x.cache"
    path.write_bytes(content)
    cache = ScanCache.load(path)
    assert not cache.entries
    assert not capsys.readouterr().out
    assert scan(encode(PROJECT), cache) == scan(encode(PROJECT))


def test_every_damaged_byte_is_noticed(tmp_path: Path):
    path = tmp_path / "x.cache"
    cache = ScanCache()
    scan(encode(PROJECT), cache)
    cache.save(path)
    content = path.read_bytes()
    for position in range(0, len(content), len(content) // 40):
        damaged = bytearray(content)
        damaged[position] ^= 4
        assert not ScanCache.from_bytes(bytes(damaged)).entries


def test_results_of_another_version_are_not_used(tmp_path: Path):
    path = tmp_path / "x.cache"
    cache = ScanCache()
    scan(encode(PROJECT), cache)
    cache.analyzer = "an older version"
    cache.save(path)
    assert not ScanCache.load(path).entries
