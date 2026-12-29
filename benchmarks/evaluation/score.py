"""Comparing predictions with labels, line by line."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from benchmarks.cases import Prediction
from benchmarks.mining.rules import is_test_file


@dataclass(frozen=True, slots=True)
class Label:
    file: str
    line: int
    # "yes" if the line is affected, "no" if not, "unsure" if the labeler could not tell.
    answer: str
    # How many candidates this one stands for, when only a sample was labeled.
    weight: float = 1.0

    def __post_init__(self) -> None:
        if self.answer not in ("yes", "no", "unsure"):
            raise ValueError(f"unknown answer {self.answer!r} for {self.file}:{self.line}")
        if "\\" in self.file:
            raise ValueError(f"paths use forward slashes: {self.file}")


@dataclass(slots=True)
class Score:
    true_positives: float = 0.0
    false_positives: float = 0.0
    false_negatives: float = 0.0
    # Predictions nobody labeled. They count neither way, and are reported.
    unjudged: list[Prediction] = field(default_factory=list)

    def __add__(self, other: Score) -> Score:
        return Score(
            self.true_positives + other.true_positives,
            self.false_positives + other.false_positives,
            self.false_negatives + other.false_negatives,
            self.unjudged + other.unjudged,
        )

    @property
    def precision(self) -> float | None:
        return _ratio(self.true_positives, self.false_positives)

    @property
    def precision_floor(self) -> float | None:
        """Precision if every prediction nobody labeled is wrong."""
        return _ratio(self.true_positives, self.false_positives + len(self.unjudged))

    @property
    def recall(self) -> float | None:
        return _ratio(self.true_positives, self.false_negatives)

    @property
    def f1(self) -> float | None:
        errors = self.false_positives + self.false_negatives
        return _ratio(2 * self.true_positives, errors)


def _ratio(hits: float, misses: float) -> float | None:
    total = hits + misses
    return hits / total if total else None


def score(
    labels: Iterable[Label], predictions: Iterable[Prediction], *, tests: bool = False
) -> Score:
    """Score one case on application code, or on test files if ``tests`` is set.

    Several predictions on one line count once. Lines labeled "unsure" are left out.
    """
    by_place: dict[tuple[str, int], Label] = {}
    for label in labels:
        if is_test_file(label.file) is not tests:
            continue
        if by_place.setdefault((label.file, label.line), label) != label:
            raise ValueError(f"conflicting labels for {label.file}:{label.line}")
    predicted = {(p.file, p.line): p for p in predictions if is_test_file(p.file) is tests}
    result = Score()
    for place, label in by_place.items():
        if label.answer == "yes":
            if place in predicted:
                result.true_positives += label.weight
            else:
                result.false_negatives += label.weight
        elif label.answer == "no" and place in predicted:
            result.false_positives += label.weight
    result.unjudged = [p for place, p in sorted(predicted.items()) if place not in by_place]
    return result
