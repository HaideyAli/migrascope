"""Create a small Django project with three branches that each change the schema.

    python scripts/make_demo.py <new directory>

- ``breaking``: renames a column and updates only some of the code
- ``fixed``: makes the same change and updates all of it
- ``compatible``: adds a nullable column, which no running version notices
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

MODELS = """\
from django.db import models


class Customer(models.Model):
    email = models.EmailField()
    name = models.CharField(max_length=200)


class Order(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="orders")
    total = models.IntegerField()


class Employee(models.Model):
    email = models.EmailField()
"""
VIEWS = """\
from django.http import JsonResponse

from shop.models import Customer, Employee


def find_customer(address):
    return Customer.objects.filter(email=address).first()


def show_customer(request, pk):
    customer = Customer.objects.get(pk=pk)
    return JsonResponse({"email": customer.email, "name": customer.name})


def staff(request):
    return JsonResponse({"emails": [e.email for e in Employee.objects.all()]})
"""
REPORTS = '''\
from django.db import connection

from shop.models import Order

TOP_CUSTOMERS = """
    SELECT c.email, SUM(o.total)
    FROM shop_customer c
    JOIN shop_order o ON o.customer_id = c.id
    GROUP BY c.email
"""


def top_customers():
    with connection.cursor() as cursor:
        cursor.execute(TOP_CUSTOMERS)
        return cursor.fetchall()


def orders_from(domain):
    return Order.objects.filter(customer__email__endswith=domain)
'''
INITIAL = """\
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="Customer",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("email", models.EmailField()),
                ("name", models.CharField(max_length=200)),
            ],
        ),
        migrations.CreateModel(
            name="Employee",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("email", models.EmailField()),
            ],
        ),
        migrations.CreateModel(
            name="Order",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("total", models.IntegerField()),
                (
                    "customer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="orders",
                        to="shop.customer",
                    ),
                ),
            ],
        ),
    ]
"""
CHANGE = """\
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("shop", "0001_initial")]
    operations = [
        {operation},
    ]
"""
RENAME = CHANGE.format(
    operation='migrations.RenameField("customer", old_name="email", new_name="contact_email")'
)
ADD = CHANGE.format(
    operation='migrations.AddField("customer", "phone", models.CharField(max_length=30, null=True))'
)

NEW_MODELS = MODELS.replace("    email =", "    contact_email =", 1)
FIXED = {
    "shop/models.py": NEW_MODELS,
    "shop/views.py": VIEWS.replace("filter(email=", "filter(contact_email=").replace(
        "customer.email", "customer.contact_email"
    ),
    "shop/reports.py": REPORTS.replace("c.email", "c.contact_email").replace(
        "customer__email", "customer__contact_email"
    ),
}
BRANCHES: dict[str, dict[str, str]] = {
    "breaking": {
        "shop/migrations/0002_rename_email.py": RENAME,
        "shop/models.py": NEW_MODELS,
        "shop/views.py": VIEWS.replace("filter(email=", "filter(contact_email="),
    },
    "fixed": {"shop/migrations/0002_rename_email.py": RENAME, **FIXED},
    "compatible": {
        "shop/migrations/0002_customer_phone.py": ADD,
        "shop/models.py": MODELS.replace(
            "max_length=200)\n",
            "max_length=200)\n    phone = models.CharField(max_length=30, null=True)\n",
        ),
    },
}
BASE = {
    "manage.py": "# Only the shop app matters for this demo.\n",
    "shop/__init__.py": "",
    "shop/migrations/__init__.py": "",
    "shop/migrations/0001_initial.py": INITIAL,
    "shop/models.py": MODELS,
    "shop/reports.py": REPORTS,
    "shop/views.py": VIEWS,
}


def create(root: Path) -> None:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _commit(root, BASE, "Add a small shop")
    for branch, files in BRANCHES.items():
        _git(root, "switch", "-q", "-c", branch, "main")
        _commit(root, files, f"Change the schema: {branch}")
    _git(root, "switch", "-q", "main")


def _commit(root: Path, files: dict[str, str], message: str) -> None:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    identity = ("-c", "user.name=Demo", "-c", "user.email=demo@example.com")
    _git(root, *identity, "commit", "-q", "-m", message)


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(["git", "-C", str(root), *arguments], check=True)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    create(Path(sys.argv[1]))
