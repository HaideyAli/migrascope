"""Saved answers. One append-only file per labeler, holding paths and lines but no code."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from benchmarks.evaluation.score import Label

# Whose answers count as ground truth, and how results describe them. A case has one labeler.
GROUND_TRUTH = {"main": "a person", "ai": "an AI model"}
LABELS = Path(__file__).resolve().parents[1] / "datasets" / "labels"


@dataclass(frozen=True, slots=True)
class Answer:
    case: str
    file: str
    line: int
    answer: str
    weight: float = 1.0
    # Suggested by a tool, and not one of the candidates.
    outside: bool = False


class Store:
    def __init__(self, role: str, labeler: str, root: Path = LABELS) -> None:
        if not re.fullmatch(r"[a-z0-9-]+", labeler):
            raise ValueError("labeler names use lower-case letters, digits and dashes")
        self.path = root / role / f"{labeler}.jsonl"
        self.answers: dict[tuple[str, str, int], Answer] = {}
        self.done: set[str] = set()
        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                record = json.loads(line)
                if "done" in record:
                    self.done.add(record["done"])
                else:
                    answer = Answer(**record)
                    # A later answer replaces an earlier one, so going back is just another line.
                    self.answers[answer.case, answer.file, answer.line] = answer

    def save(self, answer: Answer) -> None:
        self.answers[answer.case, answer.file, answer.line] = answer
        self._append(asdict(answer))

    def finish(self, case: str) -> None:
        """Record that every candidate of a case has an answer."""
        if case not in self.done:
            self.done.add(case)
            self._append({"done": case})

    def labels(self, case: str) -> list[Label]:
        return [
            Label(a.file, a.line, a.answer, a.weight)
            for a in self.answers.values()
            if a.case == case
        ]

    def _append(self, record: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(record) + "\n")


def agreement(first: Store, second: Store) -> tuple[int, float, float | None]:
    """Lines both people judged, the share they agree on, and Cohen's kappa.

    Kappa discounts the agreement two people would reach by chance. It is undefined when both
    gave one and the same answer everywhere.
    """
    shared = [k for k in first.answers if k in second.answers]
    if not shared:
        return 0, 0.0, None
    pairs = [(first.answers[k].answer, second.answers[k].answer) for k in shared]
    observed = sum(a == b for a, b in pairs) / len(pairs)
    chance = sum(
        (sum(a == kind for a, _ in pairs) / len(pairs))
        * (sum(b == kind for _, b in pairs) / len(pairs))
        for kind in ("yes", "no", "unsure")
    )
    kappa = (observed - chance) / (1 - chance) if chance < 1 else None
    return len(pairs), observed, kappa
