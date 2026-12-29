"""Scan results kept from an earlier run, and the check that they still hold.

Each file's result is stored with everything the scan looked up outside that file, and what it
found there. If all of that is the same now, scanning again would give the same result, so it
is skipped. This is what catches a file that did not change itself but uses a model that did.
"""

from __future__ import annotations

import functools
import hashlib
import io
import os
import pickle
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields
from importlib.metadata import version
from pathlib import Path
from types import MappingProxyType
from typing import Any

from migrascope.core.types import (
    Access,
    Confidence,
    Location,
    Reference,
    ReferenceKind,
    Unresolved,
    Use,
)
from migrascope.scanners.python.models import ModelField, ModelIndex, ModelInfo, ModelKey
from migrascope.scanners.python.scanner import FileScan, PythonScanner
from migrascope.scanners.watch import WHOLE, Read, Reads
from migrascope.schema.registry import Replayed
from migrascope.schema.state import Column, Database, Field, Model, ProjectState, Table

# Changes whenever the layout of the saved file does.
_FORMAT = 2
_CHECKSUM = hashlib.sha256().digest_size


# Schemas to remember. Comparing two commits needs one for each.
_SCHEMAS = 2
# Results to keep for one file. A migration check scans the same file against two schemas.
_VARIANTS = 2


@dataclass(slots=True)
class _Entry:
    # Numbers of the facts it rests on.
    facts: tuple[int, ...]
    # The result, packed. Most runs only need a few of them.
    packed: bytes


class ScanCache:
    """Results of the last scan of a project, by path."""

    def __init__(self) -> None:
        self.analyzer = _analyzer()
        # Newest first.
        self.entries: dict[str, list[_Entry]] = {}
        # A lookup and a digest of what it found.
        self.facts: list[tuple[Read, str]] = []
        self._numbers: dict[tuple[Read, str], int] = {}
        # Replayed migrations, packed, by a digest of their files.
        self._schemas: dict[str, bytes] = {}
        self._changed = False
        self.reused = 0
        self.scanned = 0

    def number(self, fact: tuple[Read, str]) -> int:
        if fact not in self._numbers:
            self._numbers[fact] = len(self.facts)
            self.facts.append(fact)
        return self._numbers[fact]

    def get(self, digest: str) -> Replayed | None:
        packed = self._schemas.pop(digest, None)
        if packed is None:
            return None
        # The one used last is kept longest.
        self._schemas[digest] = packed
        return Replayed(*_unpack(packed, _STATE))

    def put(self, digest: str, replayed: Replayed) -> None:
        self._schemas[digest] = pickle.dumps(tuple(replayed), protocol=5)
        while len(self._schemas) > _SCHEMAS:
            del self._schemas[next(iter(self._schemas))]
        self._changed = True

    def keep(self, path: str, facts: Iterable[tuple[Read, str]], packed: bytes) -> None:
        entry = _Entry(tuple(sorted(map(self.number, facts))), packed)
        self.entries[path] = [entry, *self.entries.get(path, ())][:_VARIANTS]
        self._changed = True

    def drop_missing(self, files: Mapping[str, bytes]) -> None:
        for path in [path for path in self.entries if path not in files]:
            del self.entries[path]
            self._changed = True

    @classmethod
    def load(cls, path: Path) -> ScanCache:
        """The cache saved at ``path``, or an empty one if it cannot be read."""
        try:
            return cls.from_bytes(path.read_bytes())
        except OSError:
            return cls()

    @classmethod
    def from_bytes(cls, data: bytes) -> ScanCache:
        """The cache in ``data``, or an empty one if it is damaged or from another version."""
        cache = cls()
        try:
            content = data[_CHECKSUM:]
            if hashlib.sha256(content).digest() != data[:_CHECKSUM]:
                return cache
            layout, analyzer, facts, entries, schemas = _unpack(content)
            if (layout, analyzer) != (_FORMAT, cache.analyzer):
                return cache
            cache.facts = [((name, key), digest) for name, key, digest in facts]
            for name, used, packed in entries:
                cache.entries.setdefault(name, []).append(_Entry(used, packed))
            cache._schemas = dict(schemas)
            cache._numbers = {fact: number for number, fact in enumerate(cache.facts)}
        except Exception:
            # Whatever is wrong with it, scanning again is always possible.
            return cls()
        return cache

    def save(self, path: Path) -> None:
        """Replace the file in one step, so that a run that is cut short leaves the old one."""
        if not self._changed and path.is_file():
            return
        data = self.to_bytes()
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=path.parent, prefix=path.name)
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(data)
            os.replace(name, path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise

    def to_bytes(self) -> bytes:
        everything = [(name, entry) for name, found in self.entries.items() for entry in found]
        used = set().union(*(entry.facts for _, entry in everything))
        if len(used) < len(self.facts) * 0.8:
            # Enough facts are left over from earlier versions to be worth removing.
            kept = {number: position for position, number in enumerate(sorted(used))}
            self.facts = [self.facts[number] for number in kept]
            self._numbers = {fact: number for number, fact in enumerate(self.facts)}
            for _, entry in everything:
                entry.facts = tuple(kept[number] for number in entry.facts)
        facts = [(name, key, digest) for (name, key), digest in self.facts]
        entries = [(name, entry.facts, entry.packed) for name, entry in everything]
        schemas = list(self._schemas.items())
        content = pickle.dumps((_FORMAT, self.analyzer, facts, entries, schemas), protocol=5)
        # Results are unpacked one by one later, too late to notice that something is wrong.
        return hashlib.sha256(content).digest() + content


# The few things every file may depend on: the user model, and classes that no longer exist.
_GENERAL: Read = ("general", WHOLE)


class CachedResults:
    """A cache applied to one version of a project."""

    def __init__(
        self,
        cache: ScanCache,
        files: Mapping[str, bytes],
        python: PythonScanner,
        database: Database,
    ) -> None:
        self.cache = cache
        self._facts = _Facts(files, python, database)
        cache.drop_missing(files)
        # Facts that no longer hold, by number.
        self._outdated = {
            number
            for number, (read, digest) in enumerate(cache.facts)
            if self._facts.digest(read) != digest
        }

    def get(self, path: str) -> FileScan | None:
        for entry in self.cache.entries.get(path, ()):
            if self._outdated.isdisjoint(entry.facts):
                self.cache.reused += 1
                return _restore(_unpack(entry.packed))
        return None

    def put(self, path: str, scan: FileScan, reads: Reads) -> None:
        self.cache.scanned += 1
        facts = [
            (read, self._facts.digest(read))
            for read in {*reads.everything(), ("file", path), _GENERAL}
        ]
        self.cache.keep(path, facts, pickle.dumps(_flatten(scan), protocol=5))


class _Facts:
    """What a lookup finds in the current version of the project, as a digest."""

    def __init__(
        self, files: Mapping[str, bytes], python: PythonScanner, database: Database
    ) -> None:
        self._files = files
        self._project = python.project
        self._index: ModelIndex = python.index
        index = self._index
        self._containers: dict[str, tuple[Any, Callable[[Any], object]]] = {
            "module": (python.project.paths, str),
            "model": (index.models, self._model),
            "class": (index.by_class, self._model),
            "model table": (index.by_table, self._model),
            "model name": (index.by_name, self._models),
            "query class": (index.query_classes, sorted),
            "query classes": (index.query_classes_of, tuple),
            "concrete models": (index.concrete_of, tuple),
            "fixture": (python.fixtures, tuple),
            "hint": (python.hints, sorted),
            "table": (database.tables, _table),
        }
        self._names = {
            "field name": index.field_names,
            "declared name": index.declared_names,
        }
        self._known: dict[Read, str] = {}
        self._known_models: dict[ModelKey, str] = {}

    def digest(self, read: Read) -> str:
        if read not in self._known:
            self._known[read] = self._work_out(read)
        return self._known[read]

    def _work_out(self, read: Read) -> str:
        name, key = read
        if name == "file":
            source = self._files.get(str(key))
            if source is None:
                return "missing"
            # The same text means something else once its package moves.
            module = self._project.module_name(str(key))
            return hashlib.sha256(source).hexdigest()[:32] + module
        if read == _GENERAL:
            return _digest((self._index.user_model, self._index.removed_from()))
        if name in self._names:
            names = self._names[name]
            return _digest(sorted(names)) if key == WHOLE else str(set.__contains__(names, key))
        container, describe = self._containers[name]
        if key == WHOLE:
            return _digest([(item, describe(value)) for item, value in dict.items(container)])
        if not dict.__contains__(container, key):
            return "missing"
        return _digest(describe(dict.__getitem__(container, key)))

    def _models(self, models: list[ModelInfo]) -> list[str]:
        return [self._model(model) for model in models]

    def _model(self, model: ModelInfo) -> str:
        """Everything about a model but the position of its class, which only that file uses."""
        if model.key not in self._known_models:
            self._known_models[model.key] = _digest(
                (
                    *(getattr(model, f.name) for f in fields(model) if f.name not in _APART),
                    [(name, _field(item)) for name, item in model.fields.items()],
                    [(name, key, _field(item)) for name, (key, item) in model.reverse.items()],
                    [
                        (name, key, _field(item))
                        for name, (key, item) in model.reverse_query.items()
                    ],
                    sorted(model.managers),
                    [
                        (symbol.name, symbol.module.path if symbol.module else None)
                        for symbol in (model.symbol, *model.chain)
                    ],
                )
            )
        return self._known_models[model.key]


# Parts of a model that need a description of their own.
_APART = {"fields", "reverse", "reverse_query", "managers", "symbol", "chain"}


def _field(item: ModelField) -> tuple[object, ...]:
    return tuple(getattr(item, f.name) for f in fields(item) if f.name != "line")


def _table(table: Table) -> object:
    # In order, because SELECT * hands its columns on by position.
    return table.complete, list(table.columns.items())


def _digest(value: object) -> str:
    return hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()[:32]


@functools.cache
def _analyzer() -> str:
    """Identifies this version of the analyzer, and the parsers it relies on."""
    root = Path(__file__).parent.parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    for package in ("sqlglot", "tree-sitter", "tree-sitter-python"):
        digest.update(f"{package} {version(package)}\n".encode())
    return digest.hexdigest()


# Results are packed as plain values. Nothing in the file can name a class, so loading one that
# somebody else wrote cannot run anything.


class _PlainUnpickler(pickle.Unpickler):
    def __init__(self, data: bytes, classes: Mapping[tuple[str, str], type]) -> None:
        super().__init__(io.BytesIO(data))
        self._classes = classes

    def find_class(self, module: str, name: str) -> Any:
        if (module, name) not in self._classes:
            raise pickle.UnpicklingError(f"unexpected {module}.{name}")
        return self._classes[module, name]


def _unpack(data: bytes, classes: Mapping[tuple[str, str], type] = MappingProxyType({})) -> Any:
    return _PlainUnpickler(data, classes).load()


# A schema is the exception. These classes hold values and do nothing when they are created.
_STATE = {
    (item.__module__, item.__name__): item
    for item in (Column, Database, Field, Location, Model, ProjectState, Table, Unresolved)
}


def _flatten(scan: FileScan) -> tuple[list[Any], ...]:
    return (
        [
            (
                r.location.file, r.location.line, r.table, r.column, r.access.value, r.kind.value,
                r.confidence.value, r.resolution, r.symbol, r.model, r.field, r.inserts,
                r.expressions,
            )
            for r in scan.references
        ],
        [(u.location.file, u.location.line, u.reason, u.operation) for u in scan.unresolved],
        [(u.location.file, u.location.line, u.symbol, u.target_file, u.target) for u in scan.uses],
    )  # fmt: skip


_ACCESS = {item.value: item for item in Access}
_KIND = {item.value: item for item in ReferenceKind}
_CONFIDENCE = {item.value: item for item in Confidence}


def _restore(packed: tuple[list[Any], ...]) -> FileScan:
    references, unresolved, uses = packed
    return FileScan(
        [
            Reference(
                location=Location(file, line),
                table=table,
                column=column,
                access=_ACCESS[access],
                kind=_KIND[kind],
                confidence=_CONFIDENCE[confidence],
                resolution=resolution,
                symbol=symbol,
                model=model,
                field=field,
                inserts=inserts,
                expressions=expressions,
            )
            for file, line, table, column, access, kind, confidence, resolution, symbol, model,
            field, inserts, expressions in references
        ],
        [
            Unresolved(location=Location(file, line), reason=reason, operation=operation)
            for file, line, reason, operation in unresolved
        ],
        [
            Use(
                location=Location(file, line), symbol=symbol, target_file=target_file, target=target
            )
            for file, line, symbol, target_file, target in uses
        ],
    )  # fmt: skip
