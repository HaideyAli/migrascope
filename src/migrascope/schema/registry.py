"""Replaying a project's migrations into schema snapshots."""

from __future__ import annotations

import hashlib
import heapq
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import NamedTuple, Protocol

from migrascope.core.types import Location, ParsedMigration, Unresolved
from migrascope.migrations.django import parse_django
from migrascope.migrations.python_source import (
    Constants,
    children,
    parse_python,
    text,
)
from migrascope.migrations.sql import parse_sql
from migrascope.schema.state import ProjectState

type MigrationId = tuple[str, str]
type _Current = Callable[[MigrationId], MigrationId]


_USER_MODEL = re.compile(rb"^AUTH_USER_MODEL\b[^=\n]*=\s*['\"](\w+)\.\w+['\"]", re.MULTILINE)


@dataclass(slots=True)
class Links:
    """How one Django migration is ordered relative to others."""

    dependencies: list[MigrationId] = field(default_factory=list)
    run_before: list[MigrationId] = field(default_factory=list)
    replaces: list[MigrationId] = field(default_factory=list)
    # Depends on whichever model AUTH_USER_MODEL names.
    needs_user_model: bool = False
    # Some entry could not be read, so the order may be wrong.
    incomplete: bool = False


def read_links(source: bytes) -> Links:
    links = Links()
    root = parse_python(source)
    for node in children(root):
        body = node.child_by_field_name("body")
        name = node.child_by_field_name("name")
        if node.type != "class_definition" or body is None or not name or text(name) != "Migration":
            continue
        constants = Constants(root, body)
        for statement in children(body):
            for expression in children(statement):
                left = expression.child_by_field_name("left")
                right = expression.child_by_field_name("right")
                if left is None or right is None:
                    continue
                target = {
                    "dependencies": links.dependencies,
                    "run_before": links.run_before,
                    "replaces": links.replaces,
                }.get(text(left))
                if target is None:
                    continue
                listed = constants.resolve(right)
                if listed.type not in ("list", "tuple"):
                    links.incomplete = True
                    continue
                for item in children(listed):
                    if "swappable_dependency" in text(item):
                        links.needs_user_model = True
                        continue
                    pair = [constants.string(part) for part in children(item)]
                    if item.type == "tuple" and len(pair) == 2 and pair[0] and pair[1]:
                        target.append((pair[0].value, pair[1].value))
                    else:
                        links.incomplete = True
    return links


def app_label(source: bytes) -> str | None:
    """An explicit AppConfig label, if apps.py sets exactly one."""
    root = parse_python(source)
    labels = set()
    for node in children(root):
        body = node.child_by_field_name("body")
        if node.type != "class_definition" or body is None:
            continue
        constants = Constants(root, body)
        for statement in children(body):
            for expression in children(statement):
                left = expression.child_by_field_name("left")
                if left is not None and text(left) == "label":
                    value = constants.string(expression.child_by_field_name("right"))
                    if value is not None:
                        labels.add(value.value)
    return labels.pop() if len(labels) == 1 else None


@dataclass(frozen=True, slots=True)
class _Django:
    path: str
    id: MigrationId


class Replayed(NamedTuple):
    versions: list[str]
    problems: list[Unresolved]
    replaced: set[MigrationId]
    latest: ProjectState


class History(Protocol):
    """Remembers replayed migrations between runs, by a digest of their files."""

    def get(self, digest: str) -> Replayed | None: ...
    def put(self, digest: str, replayed: Replayed) -> None: ...


class Registry:
    """Schema snapshots for every point in a project's migration history.

    ``files`` maps paths to contents. Only files under ``migrations/`` and ``apps.py`` files
    are read.
    """

    def __init__(self, files: Mapping[str, bytes], history: History | None = None) -> None:
        self._files = files
        self._labels: dict[str, str] = {}
        self.problems: list[Unresolved] = []
        # Migrations that a squashed one stands in for.
        self.replaced: set[MigrationId] = set()
        self._latest: ProjectState | None = None
        self._history = history
        self._digest = self._read_digest() if history is not None else ""
        known = history.get(self._digest) if history is not None else None
        if known is not None:
            self.versions, self.problems, self.replaced, self._latest = known
        else:
            self.versions = [*self._sql_order(), *self._django_order()]

    def _read_digest(self) -> str:
        """Identifies everything that is read here: the same digest means the same result."""
        digest = hashlib.sha256(repr(self._user_app()).encode())
        for path in sorted(self._files):
            if path.endswith("apps.py") or "migrations/" in path:
                source = self._files[path]
                digest.update(f"{path}\0{len(source)}\0".encode("utf-8", "surrogatepass") + source)
        return digest.hexdigest()

    def snapshot(self, version: str | None = None) -> ProjectState:
        """The schema right after ``version`` ran, or after every migration."""
        if version is None:
            if self._latest is None:
                self._latest = self._replay(self.versions)
                if self._history is not None:
                    found = Replayed(self.versions, self.problems, self.replaced, self._latest)
                    self._history.put(self._digest, found)
            return self._latest.copy()
        return self._replay(self.versions[: self.versions.index(version) + 1])

    def parse(self, source: bytes, path: str, state: ProjectState) -> ParsedMigration:
        """Parse a migration against ``state``, which is updated in place."""
        if path.endswith(".sql"):
            sql = source.decode("utf-8-sig", errors="replace")
            return parse_sql(sql, path, database=state.database)
        label = self.label(path)
        return parse_django(source, path, app_label=label, label_known=True, state=state)

    def label(self, path: str) -> str:
        app = PurePosixPath(path).parent.parent
        if str(app) not in self._labels:
            config = self._files.get(str(app / "apps.py"))
            explicit = app_label(config) if config is not None else None
            # Without an explicit label Django uses the last part of the app's module path.
            self._labels[str(app)] = explicit or app.name
        return self._labels[str(app)]

    def _replay(self, versions: list[str]) -> ProjectState:
        state = ProjectState()
        for path in versions:
            self.parse(self._files[path], path, state)
        return state

    def _sql_order(self) -> list[str]:
        paths = [
            p
            for p in self._files
            if p.endswith(".sql")
            and "migrations/" in p
            and "migrations" in PurePosixPath(p).parts[:-1]
            and not re.search(r"(^|[._-])(down|rollback|undo)\.sql$", PurePosixPath(p).name)
        ]
        return sorted(paths, key=_natural)

    def _django_order(self) -> list[str]:
        found: dict[MigrationId, _Django] = {}
        links: dict[MigrationId, Links] = {}
        for path in sorted(self._files):
            if "migrations/" not in path:
                continue
            parts = PurePosixPath(path)
            if parts.suffix != ".py" or parts.parent.name != "migrations" or parts.stem[0] in "_~":
                continue
            key = (self.label(path), parts.stem)
            if key in found:
                self._problem(path, f"same app label and name as {found[key].path}")
                continue
            found[key] = _Django(path, key)
            links[key] = read_links(self._files[path])

        # On a fresh database Django runs a squashed migration and skips what it replaces.
        stand_in: dict[MigrationId, MigrationId] = {}
        for key, link in links.items():
            for old in link.replaces:
                stand_in[old] = key
        self.replaced = set(stand_in)

        def current(key: MigrationId) -> MigrationId:
            seen = set()
            while key in stand_in and key not in seen:
                seen.add(key)
                key = stand_in[key]
            return key

        for old in stand_in:
            if current(old) != old:
                found.pop(old, None)

        needs: dict[MigrationId, set[MigrationId]] = {key: set() for key in found}
        ends: dict[str, list[MigrationId]] = {}
        for key in found:
            ends.setdefault(key[0], []).append(key)
        for original, link in links.items():
            key = current(original)
            if key not in needs:
                continue
            if link.incomplete:
                self._problem(found[key].path, "dependencies are partly computed")
            wanted_links = list(link.dependencies)
            if link.needs_user_model:
                app = self._user_app()
                if app is not None and app != key[0]:
                    wanted_links.append((app, "__first__"))
            for wanted in wanted_links:
                for target in self._targets(wanted, ends, found, current):
                    needs[key].add(target)
                if wanted[0] in ends and not self._targets(wanted, ends, found, current):
                    self._problem(found[key].path, f"depends on missing migration {wanted}")
            for later in link.run_before:
                if current(later) in needs:
                    needs[current(later)].add(key)
        for key, wanted_keys in needs.items():
            wanted_keys.discard(key)
        return [found[key].path for key in self._topological(needs, found)]

    def _user_app(self) -> str | None:
        """The app that owns AUTH_USER_MODEL, if any settings file sets it to a literal."""
        for path in sorted(self._files, key=lambda p: ("test" in p, p)):
            source = self._files[path]
            if path.endswith(".py") and b"AUTH_USER_MODEL" in source:
                found = _USER_MODEL.search(source)
                if found is not None:
                    return found[1].decode()
        return None

    @staticmethod
    def _targets(
        wanted: MigrationId,
        ends: dict[str, list[MigrationId]],
        found: dict[MigrationId, _Django],
        current: _Current,
    ) -> list[MigrationId]:
        app, name = wanted
        if name in ("__first__", "__latest__"):
            ordered = sorted(ends.get(app, []), key=lambda key: _natural(key[1]))
            if not ordered:
                return []
            return [ordered[0 if name == "__first__" else -1]]
        key = current(wanted)
        return [key] if key in found else []

    def _topological(
        self, needs: dict[MigrationId, set[MigrationId]], found: dict[MigrationId, _Django]
    ) -> list[MigrationId]:
        waiting = {key: len(wanted) for key, wanted in needs.items()}
        followers: dict[MigrationId, list[MigrationId]] = {}
        for key, wanted in needs.items():
            for target in wanted:
                followers.setdefault(target, []).append(key)
        # A heap keeps the order the same on every run when several could come next.
        ready = [(_natural(key[1]), key) for key, count in waiting.items() if count == 0]
        heapq.heapify(ready)
        order = []
        while ready:
            _, key = heapq.heappop(ready)
            order.append(key)
            for follower in followers.get(key, []):
                waiting[follower] -= 1
                if waiting[follower] == 0:
                    heapq.heappush(ready, (_natural(follower[1]), follower))
        stuck = sorted(set(needs) - set(order), key=lambda key: (_natural(key[1]), key))
        for key in stuck:
            self._problem(found[key].path, "circular migration dependency; order is a guess")
        return order + stuck

    def _problem(self, path: str, reason: str) -> None:
        self.problems.append(Unresolved(location=Location(path, 1), reason=reason))


def _natural(name: str) -> tuple[tuple[int, int, str], ...]:
    """Sort key that puts 9 before 10."""
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in re.split(r"(\d+)", name)
        if part
    )
