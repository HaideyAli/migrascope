"""What an expression may evaluate to, as far as finding database references needs."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import IntEnum
from typing import Literal

from migrascope.scanners.python.models import ModelKey
from migrascope.scanners.python.project import Symbol


class Certainty(IntEnum):
    # Based only on a name, such as a parameter called ``order``.
    GUESS = 0
    # Followed from an annotation or an assignment.
    INFERRED = 1
    # Written out in the same expression.
    EXACT = 2


@dataclass(frozen=True, slots=True)
class Instance:
    model: ModelKey
    certainty: Certainty = Certainty.INFERRED


@dataclass(frozen=True, slots=True)
class Query:
    """A queryset or manager."""

    model: ModelKey
    certainty: Certainty = Certainty.INFERRED
    # Names added by annotate(), which are not columns.
    extra: frozenset[str] = frozenset()
    # After values() it yields dictionaries, and after values_list() tuples.
    rows: Literal["dict", "tuple"] | None = None


@dataclass(frozen=True, slots=True)
class ModelClass:
    model: ModelKey
    certainty: Certainty = Certainty.EXACT


@dataclass(frozen=True, slots=True)
class Row:
    """A dictionary from values()."""

    model: ModelKey
    certainty: Certainty = Certainty.INFERRED


@dataclass(frozen=True, slots=True)
class Many:
    """Anything iterable. ``item`` is what it yields."""

    item: Types


@dataclass(frozen=True, slots=True)
class Pair:
    """A tuple whose positions matter, as returned by get_or_create()."""

    items: tuple[Types, ...]


@dataclass(frozen=True, slots=True)
class Named:
    """A class, function or module, inside the project or not."""

    symbol: Symbol


@dataclass(frozen=True, slots=True)
class Object:
    """An instance of a project class that is not a model."""

    symbol: Symbol


@dataclass(frozen=True, slots=True)
class Bound:
    """A method, together with what it was looked up on."""

    symbol: Symbol
    owner: Type


type Type = Instance | Query | ModelClass | Row | Many | Pair | Named | Object | Bound
# Alternatives. Empty means unknown.
type Types = tuple[Type, ...]

UNKNOWN: Types = ()
_LIMIT = 4


def union(*groups: Types) -> Types:
    """Merge alternatives. Too many to be useful counts as unknown."""
    merged = tuple(dict.fromkeys(t for group in groups for t in group))
    return merged if len(merged) <= _LIMIT else UNKNOWN


def stored(types: Types) -> Types:
    """Types after going through a variable: no longer exact, only inferred."""
    return tuple(
        replace(t, certainty=min(t.certainty, Certainty.INFERRED))
        if isinstance(t, Instance | Query | Row)
        else t
        for t in types
    )


def row_of(query: Query) -> Types:
    """One result of a query."""
    if query.rows == "dict":
        return (Row(query.model, query.certainty),)
    return (Instance(query.model, query.certainty),) if query.rows is None else UNKNOWN


def items(types: Types) -> Types:
    """What iterating over a value yields."""
    result: list[Types] = []
    for t in types:
        if isinstance(t, Query):
            result.append(row_of(t))
        elif isinstance(t, Many):
            result.append(t.item)
        elif isinstance(t, Pair):
            result.append(union(*t.items))
    return union(*result)


def many(types: Types) -> Types:
    return (Many(types),) if types else UNKNOWN
