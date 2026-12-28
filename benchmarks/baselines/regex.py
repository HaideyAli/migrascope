"""V1: regular expressions for the ways Django and SQL code name a field or model.

It ignores comments and prose, and skips files that never mention the model unless the field
name is defined only once in the project. That is about as far as text matching goes without
knowing what a variable holds.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from benchmarks.cases import Case, Prediction, is_analyzed

type _Rules = list[tuple[str, re.Pattern[str]]]

_SQL_LINE = r"\b(?:SELECT|FROM|JOIN|WHERE|UPDATE|SET|INSERT|INTO|DELETE|ORDER BY|GROUP BY|AND|ON)\b"
_LONG_STRING = re.compile(r"(\"\"\"|\'\'\').*?\1", re.DOTALL)
_SQL_STRING = re.compile(
    r"\bSELECT\b.*\bFROM\b|\bUPDATE\b.*\bSET\b|\bINSERT\s+INTO\b|\bDELETE\s+FROM\b"
    r"|\b(?:ALTER|CREATE)\s+(?:TABLE|INDEX|VIEW|TRIGGER|FUNCTION)\b",
    re.DOTALL | re.IGNORECASE,
)


def predict(case: Case, files: Mapping[str, bytes]) -> list[Prediction]:
    model = case.model_before
    table = f"{case.app}_{model.lower()}"
    # Every rule contains one of these, and a substring check is far cheaper than the rules.
    needles = [case.field] if case.field else [model.lower(), _snake(model)]
    sources = {
        path: content.decode("utf-8", errors="replace")
        for path, content in sorted(files.items())
        if any(n.encode().lower() in content.lower() for n in needles) and is_analyzed(path)
    }

    gate: re.Pattern[str] | None = None
    traversal: re.Pattern[str] | None = None
    if case.field:
        rules = _field_rules(case.field)
        in_sql = re.compile(rf"\b{re.escape(case.field)}(?:_id)?\b", re.IGNORECASE)
        defined = re.compile(
            rf"^\s+{re.escape(case.field)}\s*(?::[^=\n]+)?=\s*[\w.]*(?:Field|ForeignKey|Key)\w*[\[(]",
            re.MULTILINE,
        )
        if sum(len(defined.findall(source)) for source in sources.values()) != 1:
            # Longer names such as OrderLineSerializer or order_line_id also mention the model.
            gate = re.compile(rf"{_words(model)}|{re.escape(table)}", re.IGNORECASE)
            # A lookup across a relation can use the field without naming its model.
            traversal = re.compile(rf"__{re.escape(case.field)}\b")
    else:
        rules = _model_rules(model, table)
        in_sql = re.compile(rf"\b{re.escape(table)}\b", re.IGNORECASE)

    found = []
    for path, source in sources.items():
        relevant = gate is None or gate.search(source) is not None
        if not relevant and not (traversal and traversal.search(source)):
            continue
        sql_lines = _sql_lines(source, path)
        for number, line in enumerate(source.split("\n"), 1):
            code = _without_comment(line, path)
            if not relevant and not (traversal and traversal.search(code)):
                continue
            reason = next((name for name, rule in rules if rule.search(code)), None)
            if reason is None and number in sql_lines and in_sql.search(code):
                reason = "name in SQL"
            if reason is not None:
                found.append(Prediction(path, number, reason))
    return found


def _sql_lines(source: str, path: str) -> set[int]:
    """Lines inside SQL that spans several lines."""
    if path.endswith(".sql"):
        return set(range(1, source.count("\n") + 2))
    lines: set[int] = set()
    for match in _LONG_STRING.finditer(source):
        if _SQL_STRING.search(match.group()):
            first = source.count("\n", 0, match.start()) + 1
            lines.update(range(first, first + match.group().count("\n") + 1))
    return lines


def _parts(model: str) -> list[str]:
    return re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", model) or [model]


def _snake(model: str) -> str:
    return "_".join(_parts(model)).lower()


def _words(model: str) -> str:
    """Match OrderLine, orderline and order_line."""
    return "_?".join(re.escape(part) for part in _parts(model))


def _field_rules(field: str) -> _Rules:
    name = re.escape(field)
    # \w already matches underscores, so repeating these groups would only add ways to match the
    # same text, and a long run of underscores would take exponential time.
    lookup = rf"(?:\w+__)?{name}(?:_id)?(?:__\w+)?"
    return [
        ("attribute access", re.compile(rf"\.{name}(?:_id)?\b")),
        (
            "quoted name or lookup",
            re.compile(rf"""(['"])[-+]?{lookup}(?:\s+(?:asc|desc))?\1""", re.IGNORECASE),
        ),
        (
            "keyword argument or assignment",
            re.compile(rf"(?:^\s*|[(,]\s*){lookup}\s*(?::[^=]+)?=(?!=)"),
        ),
        ("annotated name", re.compile(rf"^\s+{name}\s*:\s*[\w\[\"']")),
        ("generated method", re.compile(rf"\bget_{name}_display\b")),
        (
            "method named after it",
            re.compile(rf"\bdef (?:resolve_|get_|validate_|clean_)?{name}\("),
        ),
        ("column in SQL", re.compile(rf"(?:{_SQL_LINE}).*\b{name}(?:_id)?\b")),
        (
            "column in lowercase SQL",
            re.compile(
                rf"\b(?:select\b.*\bfrom|update\b.*\bset|insert\s+into|delete\s+from)\b.*\b{name}\b"
                rf"|\bselect\b.*\b{name}\b.*\bfrom\b"
            ),
        ),
    ]


def _model_rules(model: str, table: str) -> _Rules:
    name, lower = re.escape(model), re.escape(model.lower())
    snake = re.escape(_snake(model))
    accessor = rf"(?:{lower}|{snake})s?"
    return [
        ("class name", re.compile(rf"(?<!['\"\w]){name}\b(?!['\"])")),
        ("quoted model name", re.compile(rf"""(['"])(?:\w+\.)*(?:{name}|{lower})\1""")),
        # Quoted annotations, such as "OrderLine | None" or "list[OrderLine]".
        ("quoted annotation", re.compile(rf"""(?::|->)\s*(['"])[\w\s.,|\[\]]*\b{name}\b""")),
        ("reverse accessor", re.compile(rf"\b(?:{lower}|{snake})_set\b|\.{accessor}\b")),
        (
            "reverse lookup",
            re.compile(rf"(?:[(,]\s*|^\s*|['\"-])(?:\w+__)?{accessor}(?:__\w+|=(?!=))"),
        ),
        ("table in SQL", re.compile(rf"\b{re.escape(table)}\b", re.IGNORECASE)),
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
