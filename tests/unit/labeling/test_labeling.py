import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from benchmarks.cases import Case, read_tree
from benchmarks.evaluation.collect import WITH_REVIEW, collect, load, save
from benchmarks.evaluation.migrascope import VARIANTS
from benchmarks.labeling.__main__ import describe, label_case
from benchmarks.labeling.candidates import LIMIT, Candidate, changed_lines, names, pool, sample
from benchmarks.labeling.order import in_order
from benchmarks.labeling.outside import judge_outside
from benchmarks.labeling.store import Answer, Store, agreement

MODELS = """from django.db import models


class Buyer(models.Model):
    email = models.TextField()


class Order(models.Model):
    buyer = models.ForeignKey(
        Buyer, models.CASCADE, related_name="orders"
    )
    note = models.TextField()
"""
VIEWS = """from shop.models import Buyer, Order


def show(buyer: Buyer):
    return buyer.email


def notes(order):
    email = "x"
    return Order.objects.filter(buyer__email=email)


UNRELATED = 1
"""
FIRST = """from django.db import migrations, models


class Migration(migrations.Migration):
    operations = [
        migrations.CreateModel("Buyer", fields=[
            ("id", models.AutoField(primary_key=True)), ("email", models.TextField())]),
        migrations.CreateModel("Order", fields=[
            ("id", models.AutoField(primary_key=True)), ("note", models.TextField()),
            ("buyer", models.ForeignKey("shop.Buyer", models.CASCADE, related_name="orders"))]),
    ]
"""
SECOND = """from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("shop", "0001_first")]
    operations = [migrations.RemoveField("buyer", "email")]
"""


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, Case]:
    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        command = ["git", "-C", str(tmp_path), "-c", "core.autocrlf=false", *identity, *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    def write(files: dict[str, str]) -> str:
        for name, text in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        git("add", "-A")
        git("commit", "-qm", "x")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    parent = write(
        {
            "shop/__init__.py": "",
            "shop/models.py": MODELS,
            "shop/views.py": VIEWS,
            "shop/migrations/__init__.py": "",
            "shop/migrations/0001_first.py": FIRST,
        }
    )
    commit = write(
        {
            "shop/models.py": MODELS.replace("    email = models.TextField()\n", "    pass\n"),
            "shop/views.py": VIEWS.replace("UNRELATED = 1", "UNRELATED = 2"),
            "shop/migrations/0002_drop.py": SECOND,
        }
    )
    case = Case(
        "o/shop", commit, parent, "shop", "RemoveField", "Buyer", "email", None, "both",
        "shop/migrations/0002_drop.py", 6, "main", None,
    )  # fmt: skip
    return tmp_path / ".git", case


def make(commit: str = "c1", field: str = "f", repo: str = "o/r") -> Case:
    return Case(
        repo, commit, "p", "shop", "RemoveField", "Buyer", field, None, "both", "m.py", 1, "main",
        None,
    )  # fmt: skip


def answers(*keys: str) -> Callable[[str], str]:
    remaining: Iterator[str] = iter(keys)
    return lambda _: next(remaining)


def test_candidates_are_name_matches_and_changed_lines(project: tuple[Path, Case]) -> None:
    git_dir, case = project
    found = pool(case, read_tree(git_dir, case.parent), git_dir)
    assert [(c.file, c.line, c.changed) for c in found] == [
        ("shop/models.py", 5, True),
        ("shop/views.py", 5, False),
        ("shop/views.py", 9, False),
        ("shop/views.py", 10, False),
        ("shop/views.py", 13, True),
    ]
    assert ("shop/migrations/0002_drop.py", 1) not in changed_lines(git_dir, case)


def test_names_include_the_related_name() -> None:
    case = make(field="buyer")
    case = Case(**{n: getattr(case, n) for n in Case.__slots__} | {"model": "Order"})
    assert names(case, {"shop/models.py": MODELS.encode()}) == [
        "buyer",
        "buyer_id",
        "get_buyer_display",
        "orders",
    ]


def test_large_cases_are_sampled_the_same_way_every_time() -> None:
    changed = [Candidate("a.py", n, True) for n in range(1, 81)]
    named = [Candidate("b.py", n, False) for n in range(1, 401)]
    everything = [*changed, *named, Candidate("tests/test_a.py", 1, False)]
    chosen = sample(make(), everything)
    assert len(chosen) == LIMIT
    assert chosen == sample(make(), everything)
    assert not any(c.file.startswith("tests") for c in chosen)
    # Every candidate is represented exactly once.
    assert sum(c.weight for c in chosen if c.changed) == pytest.approx(80)
    assert sum(c.weight for c in chosen) == pytest.approx(480)


def test_every_commit_is_used_once_before_any_is_repeated() -> None:
    cases = [make(c, f) for c in ("c1", "c2", "c3") for f in ("x", "y")]
    ordered = in_order(cases)
    assert {c.commit for c in ordered[:3]} == {"c1", "c2", "c3"}
    assert ordered == in_order(cases[::-1])
    mixed = in_order([make("c1"), make("c2"), make("c3", repo="o/s")], by_repo=True)
    assert [c.repo for c in mixed] == ["o/r", "o/s", "o/r"]


def test_answers_survive_a_restart_and_can_be_changed(tmp_path: Path) -> None:
    store = Store("dev", "main", tmp_path)
    store.save(Answer("c", "a.py", 1, "yes"))
    store.save(Answer("c", "a.py", 1, "no", 2.0))
    store.finish("c")
    again = Store("dev", "main", tmp_path)
    assert [(x.answer, x.weight) for x in again.labels("c")] == [("no", 2.0)]
    assert again.done == {"c"}
    with pytest.raises(ValueError, match="labeler"):
        Store("dev", "../x", tmp_path)


def test_agreement_between_two_people(tmp_path: Path) -> None:
    first, second = Store("dev", "one", tmp_path), Store("dev", "two", tmp_path)
    for line, (a, b) in enumerate([("yes", "yes"), ("yes", "no"), ("no", "no"), ("no", "no")], 1):
        first.save(Answer("c", "a.py", line, a))
        second.save(Answer("c", "a.py", line, b))
    first.save(Answer("c", "a.py", 9, "yes"))
    lines, share, kappa = agreement(first, second)
    # By chance they would agree on 0.5 * 0.25 + 0.5 * 0.75 = 0.5 of the lines.
    assert (lines, share, kappa) == (4, 0.75, pytest.approx(0.5))


def test_labeling_a_case(
    project: tuple[Path, Case], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_dir, case = project
    files = read_tree(git_dir, case.parent)
    chosen = pool(case, files, git_dir)
    store = Store("dev", "main", tmp_path / "labels")
    assert not label_case(case, chosen, files, store, git_dir, answers("y", "?", "m", "d", "q"))
    # Resumes at the second line, goes back to change the first, then says no to the last file.
    assert label_case(case, chosen, files, store, git_dir, answers("b", "u", "y", "r"))
    assert [(a.line, a.answer) for a in store.labels(case.id)] == [
        (5, "unsure"),
        (5, "yes"),
        (9, "no"),
        (10, "no"),
        (13, "no"),
    ]
    shown = capsys.readouterr().out
    assert "removes the field Buyer.email" in shown
    assert describe(case).startswith("o/shop, commit")


def test_tools_run_on_the_code_from_before_the_commit(
    project: tuple[Path, Case], tmp_path: Path
) -> None:
    git_dir, case = project
    outputs = list(collect([case], {"o/shop": git_dir}, list(VARIANTS), workers=1))
    [output] = outputs
    assert output.found
    lines = {t: [(p.file, p.line) for p in found] for t, found in output.predictions.items()}
    # The definition counts: Django names every field of a model in its queries.
    assert lines["migrascope"] == [
        ("shop/models.py", 5),
        ("shop/views.py", 5),
        ("shop/views.py", 10),
    ]
    assert set(lines["migrascope"]) <= set(lines[WITH_REVIEW])
    assert ("shop/views.py", 9) in lines["v0-keyword"]
    assert ("shop/views.py", 5) not in lines["no-types"]
    save(outputs, tmp_path / "raw/dev.jsonl")
    assert load(tmp_path / "raw/dev.jsonl") == outputs


def test_findings_outside_the_pool_do_not_name_the_tool(
    project: tuple[Path, Case],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git_dir, case = project
    store = Store("dev", "main", tmp_path / "labels")
    monkeypatch.setattr("benchmarks.labeling.outside.pool", lambda *_: [])
    clones = {"o/shop": git_dir}

    def ask(*_: object) -> str:
        return "y"

    judge_outside([case], store, clones, ask)
    assert not store.answers
    store.finish(case.id)
    judge_outside([case], store, clones, ask)
    assert all(a.outside and a.answer == "yes" for a in store.answers.values())
    assert ("shop/views.py", 5) in {(a.file, a.line) for a in store.answers.values()}
    assert "migrascope" not in capsys.readouterr().out.lower()
