import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from benchmarks.bugs import __main__ as bugs
from benchmarks.bugs.__main__ import Bug, check, confirm, load_bugs, to_line

MIGRATION = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [{needs}]
    operations = [{operation}]
"""
CREATE = (
    "migrations.CreateModel('Buyer', fields=[('id', models.AutoField(primary_key=True)),"
    " ('email', models.TextField())])"
)
MODEL = "from django.db import models\nclass Buyer(models.Model):\n    email = models.TextField()\n"


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, Bug]:
    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        command = ["git", "-C", str(tmp_path), "-c", "core.autocrlf=false", *identity, *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    def commit(files: dict[str, str]) -> str:
        for name, text in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        git("add", "-A")
        git("commit", "-qm", "Fix removed field")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    view = "from shop.models import Buyer\nBuyer.objects.filter(email='x')\n"
    commit(
        {
            "shop/__init__.py": "",
            "shop/models.py": MODEL,
            "shop/views.py": view,
            "shop/migrations/0001_a.py": MIGRATION.format(needs="", operation=CREATE),
        }
    )
    drop = "migrations.RemoveField('buyer', 'email')"
    cause = commit(
        {
            "shop/models.py": MODEL.replace("email = models.TextField()", "pass"),
            "shop/migrations/0002_b.py": MIGRATION.format(
                needs="('shop', '0001_a')", operation=drop
            ),
        }
    )
    fix = commit({"shop/views.py": "x = 1\n"})
    bug = Bug(
        "o-shop-1", "o/shop", cause, fix, "shop/migrations/0002_b.py", "RemoveField", "email",
        (("shop/views.py", 2),),
    )  # fmt: skip
    return tmp_path / ".git", bug


def test_a_leftover_use_counts_as_caught(project: tuple[Path, Bug]) -> None:
    git_dir, bug = project
    result = check(bug, git_dir)
    assert (result["outcome"], result["breaking_lines"], result["lines"]) == ("caught", 1, 1)


def test_the_list_survives_saving(project: tuple[Path, Bug], tmp_path: Path) -> None:
    path = tmp_path / "list.jsonl"
    path.write_text(to_line(project[1]), "utf-8")
    assert load_bugs(path) == [project[1]]


def test_a_person_confirms_each_bug_once(
    project: tuple[Path, Bug], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git_dir, bug = project
    monkeypatch.setattr(bugs, "clone", lambda *_: git_dir)
    keys: Iterator[str] = iter(["?", "y"])
    answers: dict[str, str] = {}
    saved: list[dict[str, str]] = []
    confirm([bug], answers, saved.append, Path(), lambda _: next(keys))
    assert answers == {bug.id: "yes"}
    assert len(saved) == 1
    confirm([bug], answers, saved.append, Path(), lambda _: next(keys))
    assert "Buyer.objects.filter(email='x')" in capsys.readouterr().out


def test_nothing_runs_before_every_bug_is_confirmed(
    project: tuple[Path, Bug], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = tmp_path / "list.jsonl"
    listed.write_text(to_line(project[1]), "utf-8")
    monkeypatch.setattr(bugs, "LIST", listed)
    monkeypatch.setattr(bugs, "load_bugs", lambda: load_bugs(listed))
    monkeypatch.setattr(bugs, "CONFIRMED", tmp_path / "none.json")
    monkeypatch.setattr(bugs, "RESULTS", tmp_path / "results.json")
    monkeypatch.setattr("sys.argv", ["bugs"])
    assert bugs.main() == 1
    assert not (tmp_path / "results.json").exists()
