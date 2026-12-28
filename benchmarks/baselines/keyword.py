"""V0: whole-word search for the old name, as a developer would grep for it."""

from __future__ import annotations

import re
from collections.abc import Mapping

from benchmarks.cases import Case, Prediction, is_analyzed


def predict(case: Case, files: Mapping[str, bytes]) -> list[Prediction]:
    names = (
        [case.field]
        if case.field
        else [
            case.model_before,
            f"{case.app}_{case.model_before.lower()}",
        ]
    )
    pattern = re.compile(rb"\b(?:" + b"|".join(re.escape(n.encode()) for n in names) + rb")\b")
    return [
        Prediction(path, number, "contains the old name")
        for path, content in sorted(files.items())
        if any(n.encode() in content for n in names) and is_analyzed(path)
        for number, line in enumerate(content.splitlines(), 1)
        if pattern.search(line)
    ]
