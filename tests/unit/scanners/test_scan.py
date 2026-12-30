from migrascope.core.types import Confidence
from migrascope.scanners import scan
from migrascope.scanners.scan import scan_project
from migrascope.schema.registry import Registry

FILES = {
    "shop/__init__.py": b"",
    "shop/models.py": b"from django.db import models\nclass Item(models.Model):\n"
    b"    name = models.TextField()\n",
    "shop/migrations/0001_initial.py": b"class Migration(migrations.Migration):\n"
    b"    operations = [migrations.CreateModel('Item', fields=[('name', models.TextField())])]\n",
    "shop/views.py": b"from shop.models import Item\nItem.objects.filter(name='x')\n",
    "report.sql": b"SELECT name FROM shop_item;\n",
    "README.md": b"name",
}


def test_every_source_file_is_scanned_and_migrations_are_not() -> None:
    result = scan_project(FILES, Registry(FILES).snapshot().database)
    named = {(r.location.file, r.table) for r in result.references if r.column == "name"}
    assert named == {
        ("report.sql", "shop_item"),
        ("shop/models.py", "shop_item"),
        ("shop/views.py", "shop_item"),
    }
    assert {r.confidence for r in result.references} == {Confidence.HIGH}


def test_scanning_some_paths_still_uses_the_whole_project() -> None:
    result = scan_project(FILES, Registry(FILES).snapshot().database, ["shop/views.py"])
    assert {r.location.file for r in result.references} == {"shop/views.py"}
    assert "name" in {r.column for r in result.references}


def test_a_file_that_breaks_the_scanner_is_reported(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def broken(*_: object, **__: object) -> None:
        raise KeyError("x")

    monkeypatch.setattr(scan, "scan_sql", broken)
    result = scan_project(FILES, Registry(FILES).snapshot().database)
    assert [(u.location.file, u.reason) for u in result.unresolved] == [
        ("report.sql", "internal error, file not analyzed: KeyError")
    ]
    assert result.references


def test_a_base_class_is_found_through_any_alias():
    base = (
        "from django.db import models\nclass Canvas(models.Model):\n"
        "    title = models.TextField()\n"
    )
    models = "from shop.base import Canvas as Base\nclass Painting(Base):\n    pass\n"
    use = "from shop.models import Painting\nPainting.objects.filter(title=1)\n"
    files = {"shop/base.py": base, "shop/models.py": models, "shop/views.py": use}
    files["shop/__init__.py"] = ""
    encoded = {path: source.encode() for path, source in files.items()}
    result = scan_project(encoded, Registry(encoded).snapshot().database)
    assert any(r.field == "title" and r.location.line == 2 for r in result.references)


def test_equal_finds_are_explained_by_the_argument_written_first() -> None:
    # A set of the argument names has another order in every process.
    for first, second in (("defaults", "create_defaults"), ("create_defaults", "defaults")):
        call = f"Item.objects.update_or_create({first}={{'name': 1}}, {second}={{'name': 1}})\n"
        files = FILES | {"shop/views.py": b"from shop.models import Item\n" + call.encode()}
        found = scan_project(files, Registry(files).snapshot().database, ["shop/views.py"])
        named = {r.resolution for r in found.references if r.column == "name"}
        assert named == {f"{first} argument"}
