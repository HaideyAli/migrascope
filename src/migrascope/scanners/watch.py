"""Recording what a scan looks at outside the file it is scanning.

A saved result can be used again only if everything it was based on is still the same. The
lookups are recorded where they happen, inside the containers themselves, so code that uses a
container cannot forget to mention it. A lookup that finds nothing counts too: a new module can
give a meaning to an import that led nowhere before.
"""

from __future__ import annotations

from collections.abc import ItemsView, Iterable, Iterator, KeysView, Mapping, ValuesView
from typing import Any, overload

# A container's name and the key that was looked up, or WHOLE when all of it was read.
type Read = tuple[str, object]
WHOLE = "*"


class Reads:
    """What one question was based on, including earlier answers it made use of.

    Compared by identity, because the same answer is used many times.
    """

    __slots__ = ("answers", "direct")

    def __init__(self) -> None:
        self.direct: set[Read] = set()
        self.answers: set[Reads] = set()

    def everything(self) -> set[Read]:
        found: set[Read] = set()
        seen: set[Reads] = {self}
        pending = [self]
        while pending:
            current = pending.pop()
            found |= current.direct
            fresh = current.answers - seen
            seen |= fresh
            pending += fresh
        return found


class Recorder:
    def __init__(self) -> None:
        # None while nothing is being recorded, such as when the project is first read.
        self.current: Reads | None = None

    def note(self, container: str, key: object) -> None:
        if self.current is not None:
            self.current.direct.add((container, key))

    def reuse(self, reads: Reads | None) -> None:
        if self.current is not None and reads is not None:
            self.current.answers.add(reads)


class Watched[K, V](dict[K, V]):
    """A dictionary that reports what is read from it."""

    def __init__(self, name: str, recorder: Recorder, content: Mapping[K, V]) -> None:
        super().__init__(content)
        self._name = name
        self._recorder = recorder

    def peek(self, key: K) -> V | None:
        """Read without recording it."""
        return super().get(key)

    def __getitem__(self, key: K) -> V:
        self._recorder.note(self._name, key)
        return super().__getitem__(key)

    def __contains__(self, key: object) -> bool:
        self._recorder.note(self._name, key)
        return super().__contains__(key)

    @overload
    def get(self, key: K, default: None = None, /) -> V | None: ...
    @overload
    def get(self, key: K, default: V, /) -> V: ...
    @overload
    def get[T](self, key: K, default: T, /) -> V | T: ...
    def get(self, key: K, default: Any = None, /) -> Any:
        self._recorder.note(self._name, key)
        return super().get(key, default)

    def __iter__(self) -> Iterator[K]:
        self._recorder.note(self._name, WHOLE)
        return super().__iter__()

    def __len__(self) -> int:
        self._recorder.note(self._name, WHOLE)
        return super().__len__()

    def keys(self) -> KeysView[K]:  # type: ignore[override]
        self._recorder.note(self._name, WHOLE)
        return super().keys()

    def values(self) -> ValuesView[V]:  # type: ignore[override]
        self._recorder.note(self._name, WHOLE)
        return super().values()

    def items(self) -> ItemsView[K, V]:  # type: ignore[override]
        self._recorder.note(self._name, WHOLE)
        return super().items()


class WatchedNames(set[str]):
    """A set of names that reports which ones were asked about."""

    def __init__(self, name: str, recorder: Recorder, content: Iterable[str]) -> None:
        super().__init__(content)
        self._name = name
        self._recorder = recorder

    def __contains__(self, item: object) -> bool:
        self._recorder.note(self._name, item)
        return super().__contains__(item)

    def __iter__(self) -> Iterator[str]:
        self._recorder.note(self._name, WHOLE)
        return super().__iter__()
