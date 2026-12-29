import json
from pathlib import Path

import pytest

from migrascope.cli.main import main

FIXTURES = Path(__file__).parent.parent / "fixtures"


def test_parse_sql(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["parse", str(FIXTURES / "rename_email.sql")]) == 0
    changes = json.loads(capsys.readouterr().out)["changes"]
    assert [c["operation"] for c in changes] == ["rename_column", "set_not_null"]
    assert changes[0]["location"]["line"] == 2


def test_parse_django(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["parse", str(FIXTURES / "shop/migrations/0002_rename_email.py")]) == 0
    changes = json.loads(capsys.readouterr().out)["changes"]
    assert [c["table"] for c in changes] == ["shop_customer", "shop_customer"]


@pytest.mark.parametrize("name", ["missing.sql", "notes.txt"])
def test_unreadable_input_exits_2(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["parse", str(FIXTURES / name)]) == 2
    assert capsys.readouterr().err


def test_migration_of_an_installed_package_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "venv/site-packages/x/migrations/0001_initial.py"
    path.parent.mkdir(parents=True)
    path.write_text("", "utf-8")
    assert main(["analyze", "--project", str(tmp_path), "--migration", str(path)]) == 2
    assert "installed package" in capsys.readouterr().err
