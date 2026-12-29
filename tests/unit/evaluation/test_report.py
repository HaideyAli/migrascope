import json
from pathlib import Path

import pytest

from benchmarks.cases import Case, Prediction
from benchmarks.evaluation.__main__ import owners
from benchmarks.evaluation.report import Judged, build, interval, summarize, to_markdown
from benchmarks.evaluation.score import Label, Score
from benchmarks.labeling.store import Store


def judged(commit: str, answers: str, found: list[tuple[int, str]]) -> Judged:
    """``answers`` holds y or n for lines 1, 2, 3 and so on."""
    case = Case(
        "o/r", commit, "p", "a", "RemoveField", "M", "f", None, "both", "m.py", 1, "main", None
    )
    names = {"y": "yes", "n": "no"}
    labels = [Label("a.py", n, names[letter]) for n, letter in enumerate(answers, 1)]
    predictions = [Prediction("a.py", line, "x", level) for line, level in found]
    return Judged(case, labels, set(), {"migrascope": predictions, "v0": []})


CASES = [
    judged("c1", "yyn", [(1, "high"), (3, "low")]),
    judged("c2", "yn", [(1, "high")]),
    judged("c3", "yn", []),
]


def test_summary_matches_a_hand_count() -> None:
    result = summarize(CASES, "migrascope")
    # 2 of 4 affected lines found, 1 wrong; 2 of 3 cases have at least one line found.
    assert (result["true_positives"], result["false_positives"]) == (2, 1)
    assert result["false_negatives"] == 2
    assert (result["precision"], result["recall"]) == (pytest.approx(2 / 3), 0.5)
    assert result["migration_recall"] == pytest.approx(2 / 3)
    low, high = result["recall_interval"]
    assert 0 <= low <= 0.5 <= high <= 1


def test_intervals_are_repeatable_and_need_two_commits() -> None:
    scores = [Score(1, 0, 1), Score(3, 1, 0), Score(0, 2, 2)]
    assert interval(scores, lambda s: s.recall) == interval(scores, lambda s: s.recall)
    assert interval(scores[:1], lambda s: s.recall) is None
    assert interval([Score(2, 0, 0)] * 3, lambda s: s.recall) == (1.0, 1.0)


def test_unsampled_candidates_are_not_counted_as_unjudged() -> None:
    case = judged("c1", "y", [(1, "high"), (50, "high"), (60, "high")])
    case.unsampled = {("a.py", 50)}
    assert [p.line for p in case.score("migrascope").unjudged] == [60]


def test_report_tables() -> None:
    data = build(CASES, 0, ["v0", "migrascope"])
    assert data["confidence"]["high"]["precision"] == 1.0
    assert data["confidence"]["low"]["precision"] == 0.0
    assert data["tests"] == {}
    json.dumps(data)
    text = to_markdown(data, "Development results")
    assert "3 labeled cases from 3 commits, 7 labeled lines" in text
    assert "Cases labeled: 3 by a person." in text
    assert "| v0 | n/a | 0.0%" in text


def test_report_says_who_labeled_the_cases() -> None:
    mixed = [judged("c1", "y", []), judged("c2", "y", []), judged("c3", "n", [])]
    mixed[1].labeled_by = mixed[2].labeled_by = "an AI model"
    data = build(mixed, 0, ["v0", "migrascope"])
    assert data["cases_labeled_by"] == {"a person": 1, "an AI model": 2}
    assert "1 by a person and 2 by an AI model" in to_markdown(data, "Results")


def test_a_case_has_one_labeler(tmp_path: Path) -> None:
    first, second = Store("dev", "main", tmp_path), Store("dev", "ai", tmp_path)
    first.finish("a")
    second.finish("b")
    assert owners([first, second]) == {"a": first, "b": second}
    second.finish("a")
    with pytest.raises(ValueError, match="a is labeled in"):
        owners([first, second])
