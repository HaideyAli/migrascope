"""The command line, run the way the GitHub Action runs it, on a real Git repository."""

import json
from pathlib import Path

import pytest

from migrascope.cli.main import main
from scripts.make_demo import create


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("demo") / "project"
    create(root)
    return root


def diff(demo: Path, branch: str, *options: str) -> int:
    return main(["diff", "--project", str(demo), "--base", "main", "--head", branch, *options])


@pytest.mark.parametrize(
    ("branch", "verdict", "code"),
    [("breaking", "breaking", 1), ("fixed", "deploy_order_risk", 0), ("compatible", "ok", 0)],
)
def test_verdicts(
    demo: Path, branch: str, verdict: str, code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert diff(demo, branch, "--format", "json") == code
    assert json.loads(capsys.readouterr().out)["verdict"] == verdict


def test_breaking_lines(demo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    diff(demo, "breaking", "--format", "json")
    [change] = json.loads(capsys.readouterr().out)["changes"]
    found = {
        (f["location"]["file"], f["location"]["line"])
        for f in change["findings"]
        if f["status"] == "breaking"
    }
    assert found == {
        ("shop/views.py", 12),
        ("shop/reports.py", 6),
        ("shop/reports.py", 9),
        ("shop/reports.py", 20),
    }


def test_summary_and_annotations(
    demo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    summary.write_text("before\n")
    diff(demo, "breaking", "--summary", str(summary), "--annotations")
    assert "::error file=shop/views.py,line=12," in capsys.readouterr().out
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("before\n") and "## Migrascope" in text


def test_working_directory_commands(
    demo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(demo)
    assert main(["analyze", "--migration", "shop/migrations/0001_initial.py"]) == 0
    assert main(["index"]) == 0
    assert "1 migrations, 3 tables" in capsys.readouterr().out
    assert main(["explain", "shop_customer.email"]) == 0
    assert "shop/reports.py:6" in capsys.readouterr().out


def test_init_does_not_overwrite(tmp_path: Path) -> None:
    assert main(["init", "--project", str(tmp_path)]) == 0
    assert (tmp_path / "migrascope.toml").is_file()
    assert main(["init", "--project", str(tmp_path)]) == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ["diff", "--base", "no-such-branch"],
        ["diff", "--base", "--output=x"],
        ["analyze", "--migration", "missing.py"],
        ["analyze", "--migration", "notes.txt"],
        ["index", "--project", "no-such-directory"],
    ],
)
def test_mistakes_exit_2(demo: Path, arguments: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(demo)
    try:
        assert main(arguments) == 2
    except SystemExit as stop:
        assert stop.code == 2
