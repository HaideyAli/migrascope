import pytest

from benchmarks.cases import Prediction
from benchmarks.evaluation.score import Label, Score, score


def at(*lines: int, file: str = "a.py") -> list[Prediction]:
    return [Prediction(file, line, "x") for line in lines]


def test_hand_computed_example() -> None:
    # Lines 1-4 are affected. The tool finds 1, 2 and 3, and wrongly reports 5.
    labels = [Label("a.py", n, "yes") for n in (1, 2, 3, 4)]
    labels += [Label("a.py", n, "no") for n in (5, 6)]
    result = score(labels, at(1, 2, 3, 5))
    assert (result.true_positives, result.false_positives, result.false_negatives) == (3, 1, 1)
    assert (result.precision, result.recall, result.f1) == (0.75, 0.75, 0.75)


def test_precision_and_recall_differ() -> None:
    labels = [Label("a.py", 1, "yes"), *[Label("a.py", n, "no") for n in (2, 3, 4)]]
    result = score(labels, at(1, 2, 3, 4))
    assert (result.precision, result.recall) == (0.25, 1.0)
    assert result.f1 == pytest.approx(0.4)


def test_sampled_labels_are_weighted() -> None:
    # One labeled "no" stands for ten unlabeled candidates.
    labels = [Label("a.py", 1, "yes", 2.0), Label("a.py", 2, "no", 10.0)]
    result = score(labels, at(1, 2))
    assert result.precision == pytest.approx(2 / 12)


def test_repeated_predictions_count_once() -> None:
    result = score([Label("a.py", 1, "yes")], at(1, 1, 1))
    assert (result.true_positives, result.false_positives) == (1, 0)


def test_unsure_and_unlabeled_lines_count_neither_way() -> None:
    result = score([Label("a.py", 1, "unsure")], at(1, 9))
    assert (result.precision, result.recall) == (None, None)
    assert [p.line for p in result.unjudged] == [9]


def test_same_line_in_another_file_does_not_match() -> None:
    result = score([Label("a.py", 1, "yes")], at(1, file="b.py"))
    assert (result.true_positives, result.false_negatives) == (0, 1)


def test_test_files_are_scored_separately() -> None:
    labels = [Label("a.py", 1, "yes"), Label("tests/test_a.py", 1, "yes")]
    predictions = at(1, file="tests/test_a.py")
    assert score(labels, predictions).recall == 0.0
    assert score(labels, predictions, tests=True).recall == 1.0


def test_scores_add_up_across_cases() -> None:
    total = Score(1, 1, 0) + Score(2, 0, 1)
    assert (total.precision, total.recall) == (0.75, 0.75)


def test_nothing_to_find_and_nothing_reported() -> None:
    assert score([Label("a.py", 1, "no")], []).precision is None


def test_bad_labels_are_rejected() -> None:
    with pytest.raises(ValueError, match="unknown answer"):
        Label("a.py", 1, "maybe")
    with pytest.raises(ValueError, match="forward slashes"):
        Label("a\\b.py", 1, "yes")
    with pytest.raises(ValueError, match="conflicting"):
        score([Label("a.py", 1, "yes"), Label("a.py", 1, "no")], [])


def test_worst_case_counts_unjudged_predictions_as_wrong() -> None:
    result = score([Label("a.py", 1, "yes")], at(1, 7, 8, 9))
    assert (result.precision, result.precision_floor) == (1.0, 0.25)
