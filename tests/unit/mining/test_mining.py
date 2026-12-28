import os
import subprocess
from pathlib import Path

import pytest

from benchmarks.mining import manifest
from benchmarks.mining.clone import Repo, load_repos
from benchmarks.mining.mine import MinedRepo, mine
from benchmarks.mining.rules import is_code_file, is_test_file


class History:
    """A throwaway repository built one commit at a time."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.count = 0
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        identity = {
            f"GIT_{who}_{what}": value
            for who in ("AUTHOR", "COMMITTER")
            for what, value in (
                ("NAME", "t"),
                ("EMAIL", "t@example.invalid"),
                ("DATE", "2020-01-01T00:00:00Z"),
            )
        }
        command = ["git", "-C", str(self.path), "-c", "core.autocrlf=false", *args]
        return subprocess.run(
            command, check=True, capture_output=True, text=True, env={**os.environ, **identity}
        ).stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for name, content in files.items():
            target = self.path / name
            if content is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def migrate(self, *operations: str, code: int = 1, extra: str = "", app: str = "shop") -> str:
        self.count += 1
        files: dict[str, str | None] = {
            f"{app}/migrations/{self.count:04}_x.py": migration(*operations, extra=extra)
        }
        files |= {f"shop/code_{i}.py": f"x = {self.count}\n" for i in range(code)}
        return self.commit(files)

    def mine(self) -> MinedRepo:
        repo = Repo("owner/project", "dev", self.git("rev-parse", "HEAD"))
        return mine(repo, self.path / ".git")


def migration(*operations: str, extra: str = "") -> str:
    body = "".join(f"        migrations.{o},\n" for o in operations)
    return f"class Migration(migrations.Migration):\n    {extra}\n    operations = [\n{body}    ]\n"


@pytest.fixture
def history(tmp_path: Path) -> History:
    result = History(tmp_path)
    result.commit({"README": "start"})
    return result


def reasons(mined: MinedRepo) -> list[str]:
    return [e["reason"] for e in mined.excluded]


REMOVE = "RemoveField('customer', 'email')"


def test_case_records_commit_and_parent(history: History) -> None:
    parent = history.git("rev-parse", "HEAD")
    sha = history.migrate("RenameField('customer', 'email', 'mail')", code=2)
    mined = history.mine()
    assert mined.excluded == []
    [case] = mined.cases
    assert (case["commit"], case["parent"], case["code_files"]) == (sha, parent, 2)
    assert (case["operation"], case["model"], case["field"], case["new_name"]) == (
        "RenameField",
        "customer",
        "email",
        "mail",
    )
    assert (case["group"], case["file"]) == ("main", "shop/migrations/0001_x.py")


@pytest.mark.parametrize(("code", "group"), [(0, "zero_code"), (1, "main"), (15, "main")])
def test_groups(history: History, code: int, group: str) -> None:
    history.migrate(REMOVE, code=code)
    assert [c["group"] for c in history.mine().cases] == [group]


def test_too_many_code_files(history: History) -> None:
    history.migrate(REMOVE, code=16)
    mined = history.mine()
    assert (mined.cases, reasons(mined)) == ([], ["too_many_code_files"])


def test_migration_deleted_later_is_still_found(history: History) -> None:
    history.migrate(REMOVE)
    history.commit({"shop/migrations/0001_x.py": None})
    assert len(history.mine().cases) == 1


def test_renumbered_migration_is_not_a_second_case(history: History) -> None:
    history.migrate(REMOVE)
    history.git("mv", "shop/migrations/0001_x.py", "shop/migrations/0002_x.py")
    history.commit({})
    mined = history.mine()
    assert (len(mined.cases), mined.excluded) == (1, [])


def test_reapplied_change_is_a_duplicate(history: History) -> None:
    history.migrate(REMOVE)
    history.commit({"shop/migrations/0001_x.py": None})
    history.migrate("RemoveField(model_name='Customer', name='email')")
    mined = history.mine()
    assert (len(mined.cases), reasons(mined)) == (1, ["duplicate_change"])


def test_squashed_migration(history: History) -> None:
    history.migrate(REMOVE, extra="replaces = [('shop', '0001')]")
    assert reasons(history.mine()) == ["squashed_migration"]


def test_test_app_migration(history: History) -> None:
    history.migrate(REMOVE, app="tests/shop")
    assert reasons(history.mine()) == ["test_app_migration"]


def test_root_commit_has_no_parent(tmp_path: Path) -> None:
    history = History(tmp_path)
    history.migrate(REMOVE)
    assert reasons(history.mine()) == ["no_parent_commit"]


def test_south_migration(history: History) -> None:
    history.commit({"shop/migrations/0001_x.py": "class Migration(SchemaMigration):\n    pass\n"})
    assert reasons(history.mine()) == ["south_migration"]


def test_raw_sql_only(history: History) -> None:
    history.migrate("RunSQL('ALTER TABLE t DROP COLUMN a')")
    assert reasons(history.mine()) == ["raw_sql_only"]


def test_computed_target(history: History) -> None:
    history.migrate("RemoveField('customer', NAME)")
    assert reasons(history.mine()) == ["unresolved_operation"]


@pytest.mark.parametrize(
    "operations",
    [
        ["CreateModel('Customer', fields=[])", REMOVE],
        [REMOVE, "AddField('customer', 'email', models.TextField())"],
        [REMOVE, "AddField('customer', 'email', models.ManyToManyField('E'))"],
        ["CreateModel('Customer', fields=[])", "DeleteModel('Customer')"],
    ],
)
def test_added_in_same_commit(history: History, operations: list[str]) -> None:
    history.migrate(*operations)
    mined = history.mine()
    assert (mined.cases, reasons(mined)) == ([], ["added_in_same_commit"])


def test_replacement_through_temporary_field(history: History) -> None:
    history.migrate(
        "AddField('customer', 'email_new', models.TextField())",
        REMOVE,
        "RenameField('customer', 'email_new', 'email')",
    )
    mined = history.mine()
    assert (mined.cases, reasons(mined)) == ([], ["added_in_same_commit"] * 2)


def test_state_and_database_halves_become_one_case(history: History) -> None:
    history.migrate(f"SeparateDatabaseAndState([migrations.{REMOVE}], [migrations.{REMOVE}])")
    assert [c["scope"] for c in history.mine().cases] == ["both"]


def test_halves_in_separate_commits_stay_separate(history: History) -> None:
    history.migrate(f"SeparateDatabaseAndState(state_operations=[migrations.{REMOVE}])")
    history.migrate(f"SeparateDatabaseAndState(database_operations=[migrations.{REMOVE}])")
    assert [c["scope"] for c in history.mine().cases] == ["state", "database"]


def test_change_table_name_is_not_a_model_rename(history: History) -> None:
    history.migrate("AlterModelTable('customer', 'clients')")
    mined = history.mine()
    assert (mined.cases, mined.excluded) == ([], [])


def test_dataset_is_repeatable_and_detects_changes(history: History, tmp_path: Path) -> None:
    history.migrate(REMOVE)
    first, second = (manifest.build([history.mine()]) for _ in range(2))
    assert manifest.digest(first) == manifest.digest(second)
    output = tmp_path / "out"
    manifest.write(first, output)
    assert manifest.differing(second, output) == []
    (output / "dev/project.cases.jsonl").write_text("edited")
    assert manifest.differing(second, output) == ["dev/project.cases.jsonl"]


@pytest.mark.parametrize(
    ("path", "test", "code"),
    [
        ("a/models.py", False, True),
        ("a/tests/models.py", True, False),
        ("a/test_models.py", True, False),
        ("a/conftest.py", True, False),
        ("a/latest.py", False, True),
        ("a/migrations/0001.py", False, False),
        ("a/models.html", False, False),
    ],
)
def test_file_kinds(path: str, test: bool, code: bool) -> None:
    assert (is_test_file(path), is_code_file(path)) == (test, code)


def test_split_is_frozen() -> None:
    assert {r.name: r.role for r in load_repos()} == {
        "zulip/zulip": "dev",
        "saleor/saleor": "dev",
        "netbox-community/netbox": "heldout",
        "wagtail/wagtail": "heldout",
        "pretix/pretix": "heldout",
    }
