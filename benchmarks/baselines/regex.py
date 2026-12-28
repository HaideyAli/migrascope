"""V1: regular expressions for the ways Django and SQL code name a field or model.

It ignores comments and prose, and skips files that never mention the model. That is about as
far as text matching goes without knowing what a variable holds.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from benchmarks.cases import Case, Prediction, is_analyzed

_SQL_LINE = r"\b(?:SELECT|FROM|JOIN|WHERE|UPDATE|SET|INSERT|INTO|DELETE|ORDER BY|GROUP BY|AND|ON)\b"


def predict(case: Case, files: Mapping[str, bytes]) -> list[Prediction]:
    model = case.model_before
    table = f"{case.app}_{model.lower()}"
    gate: re.Pattern[str] | None = None
    traversal: re.Pattern[str] | None = None
    if case.field:
        rules = _field_rules(case.field)
        gate = re.compile(rf"\b(?:{_words(model)}|{re.escape(table)})(?:s|_set)?\b", re.IGNORECASE)
        # A lookup across a relation can use the field without naming its model.
        traversal = re.compile(rf"__{re.escape(case.field)}\b")
    else:
        rules = _model_rules(model, table)

    # Every rule contains one of these, and a substring check is far cheaper than the rules.
    needles = [case.field] if case.field else [model, model.lower()]
    found = []
    for path, content in sorted(files.items()):
        if not any(n.encode() in content for n in needles) or not is_analyzed(path):
            continue
        source = content.decode("utf-8", errors="replace")
        relevant = gate is None or gate.search(source) is not None
        if not relevant and not (traversal and traversal.search(source)):
            continue
        for number, line in enumerate(source.split("\n"), 1):
            code = _without_comment(line, path)
            if not relevant and not (traversal and traversal.search(code)):
                continue
            reason = next((name for name, rule in rules if rule.search(code)), None)
            if reason is not None:
                found.append(Prediction(path, number, reason))
    return found


def _words(model: str) -> str:
    """Match OrderLine, orderline and order_line."""
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", model) or [model]
    return "_?".join(re.escape(part) for part in parts)


def _field_rules(field: str) -> list[tuple[str, re.Pattern[str]]]:
    name = re.escape(field)
    lookup = rf"(?:\w+__)*{name}(?:_id)?(?:__\w+)*"
    return [
        ("attribute access", re.compile(rf"\.{name}(?:_id)?\b")),
        ("quoted name or lookup", re.compile(rf"""(['"])[-+]?{lookup}\1""")),
        (
            "keyword argument or assignment",
            re.compile(rf"(?:^\s*|[(,]\s*){lookup}\s*(?::[^=]+)?=(?!=)"),
        ),
        ("generated method", re.compile(rf"\bget_{name}_display\b")),
        ("column in SQL", re.compile(rf"(?:{_SQL_LINE}).*\b{name}(?:_id)?\b")),
    ]


def _model_rules(model: str, table: str) -> list[tuple[str, re.Pattern[str]]]:
    name, lower = re.escape(model), re.escape(model.lower())
    return [
        ("class name", re.compile(rf"(?<!['\"\w]){name}\b(?!['\"])")),
        ("quoted model name", re.compile(rf"""(['"])(?:\w+\.)?(?:{name}|{lower})\1""")),
        ("reverse accessor", re.compile(rf"\b{lower}_set\b")),
        ("table in SQL", re.compile(rf"\b{re.escape(table)}\b")),
    ]


def _without_comment(line: str, path: str) -> str:
    marker = "--" if path.endswith(".sql") else "#"
    quote = None
    for index, char in enumerate(line):
        if quote is not None:
            if char == quote and line[index - 1] != "\\":
                quote = None
        elif char in "'\"":
            quote = char
        elif line.startswith(marker, index):
            return line[:index]
    return line
