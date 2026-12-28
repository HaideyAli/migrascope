"""Each switch must remove what it names, and nothing may crash without it."""

from collections.abc import Mapping

import pytest

from migrascope.core.features import ALL_FEATURES, Features
from migrascope.core.types import Confidence
from migrascope.scanners.scan import ProjectScanner
from migrascope.schema.registry import Registry

FILES = {
    "shop/__init__.py": b"",
    "shop/migrations/__init__.py": b"",
    "shop/migrations/0001_a.py": b"""from django.db import migrations, models
class Migration(migrations.Migration):
    operations = [migrations.CreateModel("Buyer", fields=[
        ("id", models.AutoField(primary_key=True)), ("email", models.TextField())]),
        migrations.CreateModel("Staff", fields=[
        ("id", models.AutoField(primary_key=True)), ("name", models.TextField())])]
""",
    "shop/models.py": b"""from django.db import models
class Buyer(models.Model):
    email = models.TextField()
class Staff(models.Model):
    name = models.TextField()
""",
    "shop/typed.py": b"""from shop.models import Buyer
def show(buyer: Buyer):
    return buyer.email
""",
    "shop/constant.py": b"""from shop.models import Buyer
FIELD = "email"
Buyer.objects.values(FIELD)
""",
    "shop/alias.sql": b"SELECT b.email FROM shop_buyer b JOIN shop_staff s ON s.id = b.id",
    "shop/shared.sql": b"SELECT b.id FROM shop_buyer b, shop_staff s",
    "shop/plain.sql": b"SELECT email FROM shop_buyer JOIN shop_staff ON true",
}


def certain(files: Mapping[str, bytes], features: Features, path: str) -> bool:
    """Whether a use of Buyer.email, or its id in shared.sql, is tied to the right table."""
    scanner = ProjectScanner(files, Registry(files).snapshot().database, features)
    return any(
        (r.table, r.column) == ("shop_buyer", "id" if path == "shop/shared.sql" else "email")
        and r.location.file == path
        and r.confidence is not Confidence.LOW
        for r in scanner.scan().references
    )


@pytest.mark.parametrize(
    ("features", "path"),
    [
        (Features(types=False), "shop/typed.py"),
        (Features(constants=False), "shop/constant.py"),
        (Features(aliases=False), "shop/shared.sql"),
        (Features(schema=False), "shop/plain.sql"),
    ],
)
def test_a_switch_removes_what_it_names(features: Features, path: str) -> None:
    assert certain(FILES, ALL_FEATURES, path)
    assert not certain(FILES, features, path)


def test_without_imports_only_the_class_name_counts() -> None:
    files = {
        **FILES,
        "shop/other.py": b"class Buyer:\n    pass\n",
        "shop/user.py": b"from shop.other import Buyer\nBuyer.objects.values('email')\n",
    }
    assert not certain(files, ALL_FEATURES, "shop/user.py")
    assert certain(files, Features(imports=False), "shop/user.py")
