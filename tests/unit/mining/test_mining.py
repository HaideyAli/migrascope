import os
import shutil
import subprocess
from pathlib import Path

import pytest

from benchmarks.mining import manifest
from benchmarks.mining import mine as mine_module
from benchmarks.mining.__main__ import publish
from benchmarks.mining.clone import Repo, load_repos
from benchmarks.mining.mine import MinedRepo, MiningError, clone_and_mine, mine
from benchmarks.mining.rules import is_code_file, is_test_file

_OPTIONS = ["-c", "core.autocrlf=false", "-c", "gc.auto=0", "-c", "core.fsync=none"]


class History:
    """A throwaway repository built one commit at a time."""

    def __init__(self, path: Path, *, new: bool = True) -> None:
        self.path = path
        self.count = 0
        if new:
            self.git("init", "-q", "-b", "main", "--template=")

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
        command = ["git", "-C", str(self.path), *_OPTIONS, *args]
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
        return self.head()

    def head(self) -> str:
        """The current commit, read directly because starting Git is slow on Windows."""
        head = (self.path / ".git/HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            return (self.path / ".git" / head[5:]).read_text(encoding="utf-8").strip()
        return head

    def migrate(self, *operations: str, code: int = 1, extra: str = "", app: str = "shop") -> str:
        self.count += 1
        files: dict[str, str | None] = {
            f"{app}/migrations/{self.count:04}_x.py": migration(*operations, extra=extra)
        }
        files |= {f"shop/code_{i}.py": f"x = {self.count}\n" for i in range(code)}
        return self.commit(files)

    def mine(self) -> MinedRepo:
        repo = Repo("owner/project", "dev", self.head())
        return mine(repo, self.path / ".git")


def migration(*operations: str, extra: str = "") -> str:
    body = "".join(f"        migrations.{o},\n" for o in operations)
    return f"class Migration(migrations.Migration):\n    {extra}\n    operations = [\n{body}    ]\n"


@pytest.fixture(scope="session")
def started(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repository with one commit, copied by every test."""
    path = tmp_path_factory.mktemp("started")
    History(path).commit({"README": "start"})
    return path


@pytest.fixture
def history(tmp_path: Path, started: Path) -> History:
    path = tmp_path / "repo"
    shutil.copytree(started, path)
    return History(path, new=False)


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


FILLER = [f"AddIndex('m{i}', models.Index(fields=['a']))" for i in range(12)]


def test_new_change_in_a_replaced_migration_is_found(history: History) -> None:
    history.migrate(*FILLER, "RemoveField('customer', 'phone')")
    history.git("rm", "-q", "shop/migrations/0001_x.py")
    sha = history.migrate(*FILLER, "RemoveField('customer', 'phone')", REMOVE)
    status = history.git("show", "--format=", "--name-status", "-M50%", sha)
    assert status.splitlines()[-1].startswith("R"), "Git must see this as a rename"
    mined = history.mine()
    assert [c["field"] for c in mined.cases] == ["phone", "email"]
    assert mined.excluded == []


def test_merge_commits_are_skipped(history: History) -> None:
    history.git("switch", "-q", "-c", "side")
    history.migrate(REMOVE)
    history.git("switch", "-q", "main")
    history.commit({"other.txt": "x"})
    history.git("merge", "-q", "--no-ff", "--no-commit", "side")
    history.migrate("DeleteModel('Order')")
    assert [c["operation"] for c in history.mine().cases] == ["RemoveField"]


def test_oversized_commit_still_counts_as_the_earlier_one(history: History) -> None:
    history.migrate(REMOVE, code=16)
    history.commit({"shop/migrations/0001_x.py": None})
    history.migrate(REMOVE)
    assert reasons(history.mine()) == ["too_many_code_files", "duplicate_change"]


def test_field_on_a_renamed_model_keeps_its_old_model_name(history: History) -> None:
    history.migrate("RenameModel('Order', 'Sale')", "RemoveField('sale', 'note')")
    mined = history.mine()
    assert mined.excluded == []
    assert [(c["model"], c["parent_model"]) for c in mined.cases] == [
        ("Order", None),
        ("sale", "Order"),
    ]


def test_field_on_a_created_then_renamed_model_is_excluded(history: History) -> None:
    history.migrate(
        "CreateModel('Tmp', fields=[])", "RenameModel('Tmp', 'Sale')", "RemoveField('sale', 'x')"
    )
    mined = history.mine()
    assert [c["operation"] for c in mined.cases] == []
    assert set(reasons(mined)) == {"added_in_same_commit"}


def test_migration_named_like_a_test_is_not_a_test_app(history: History) -> None:
    history.commit({"shop/migrations/0002_remove_ab_test.py": migration(REMOVE), "shop/a.py": ""})
    assert len(history.mine().cases) == 1


@pytest.mark.parametrize("operation", ["custom.SafeRemoveField('c', 'x')", "*build()"])
def test_opaque_operation_is_recorded(history: History, operation: str) -> None:
    source = f"class Migration(migrations.Migration):\n    operations = [{operation}]\n"
    history.commit({"shop/migrations/0001_x.py": source})
    assert reasons(history.mine()) == ["opaque_operation"]


def test_heldout_errors_do_not_reveal_details(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail(*_: object) -> None:
        raise ValueError("secret source text")

    monkeypatch.setattr(mine_module, "ensure_clone", fail)
    with pytest.raises(MiningError) as caught:
        clone_and_mine(Repo("owner/project", "heldout", "0"), tmp_path)
    assert str(caught.value) == "owner/project: ValueError"
    assert caught.value.__suppress_context__


def test_frozen_dataset_is_not_overwritten(tmp_path: Path) -> None:
    assert publish({"manifest.json": b"1"}, tmp_path) == 0
    assert publish({"manifest.json": b"2"}, tmp_path) == 1
    assert (tmp_path / "manifest.json").read_bytes() == b"1"
    assert publish({"manifest.json": b"2"}, tmp_path, refreeze=True) == 0
    assert (tmp_path / "manifest.json").read_bytes() == b"2"
