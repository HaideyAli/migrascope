"""Finds the code a set of new migrations would break.

The new code is scanned against the new schema, with every removed name put back and marked as
removed. A reference that lands on one of those is code still using something that is gone.
Scanning this way, rather than searching the new code for old names, keeps its real types and
imports: ``customer.email`` counts only if ``customer`` is the changed model.

The old code is scanned as well. What it uses and the new code does not is resolved, but it
will fail if the migration runs while the old version is still serving traffic.
"""

from __future__ import annotations

import copy
import difflib
import itertools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath

from migrascope.analysis.advice import safe_path
from migrascope.analysis.changes import Target, trace
from migrascope.config import Config, Severity, Status
from migrascope.core.features import ALL_FEATURES, Features
from migrascope.core.types import (
    ALL_COLUMNS,
    ANY_TABLE,
    Access,
    Confidence,
    Location,
    Operation,
    ParsedMigration,
    Reference,
    ReferenceKind,
    SchemaChange,
    Unresolved,
)
from migrascope.graph.graph import DependencyGraph
from migrascope.scanners.python.models import ModelField, ModelIndex, ModelInfo
from migrascope.scanners.python.project import Symbol
from migrascope.scanners.scan import ProjectScan, ProjectScanner, is_application_code
from migrascope.schema.registry import Registry
from migrascope.schema.state import Column, Database, ProjectState, Table

# Beyond this many files, listing indirect callers costs more than it tells anyone.
_MAX_CALLER_FILES = 300


@dataclass(frozen=True, slots=True)
class Node:
    """A node of the dependency graph: a column, table, field, model, function or place."""

    kind: str
    name: str

    def __str__(self) -> str:
        return f"{self.kind} {self.name}"


@dataclass(frozen=True, slots=True, kw_only=True)
class Finding:
    change: SchemaChange
    status: Status
    severity: Severity
    confidence: Confidence
    message: str
    # Where the code is, or the migration itself for a deploy-order risk.
    location: Location
    reference: Reference | None
    # From the changed thing to the code, as in: column, field, function, place.
    path: tuple[str, ...]
    in_tests: bool = False
    # Functions that reach this one through calls, nearest first.
    callers: tuple[str, ...] = ()


@dataclass(slots=True)
class ChangeReport:
    label: str
    change: SchemaChange
    findings: list[Finding] = field(default_factory=list)
    safe_path: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Report:
    migrations: list[str] = field(default_factory=list)
    changes: list[ChangeReport] = field(default_factory=list)
    # Parts of the migrations and the code that could not be read, so a use may be missing.
    unread_migrations: list[Unresolved] = field(default_factory=list)
    unread_code: list[Unresolved] = field(default_factory=list)
    files_scanned: int = 0

    @property
    def findings(self) -> list[Finding]:
        return [finding for change in self.changes for finding in change.findings]

    def count(self, status: Status) -> int:
        return sum(finding.status is status for finding in self.findings)

    @property
    def verdict(self) -> str:
        if self.count(Status.BREAKING):
            return "breaking"
        if self.count(Status.DEPLOY_ORDER_RISK):
            return "deploy_order_risk"
        if self.count(Status.UNRESOLVED) or self.unread_migrations:
            return "needs_review"
        return "ok"

    def fails(self, config: Config) -> bool:
        failing = {"breaking": ("breaking",), "risk": ("breaking", "deploy_order_risk")}
        return self.verdict in failing.get(config.fail_on, ())


def compare(base: Mapping[str, bytes], head: Mapping[str, bytes], config: Config) -> Report:
    """Analyze the migrations that ``head`` adds to ``base``."""
    old, new = Registry(base), Registry(head)
    known = set(old.versions)
    added = [path for path in new.versions if path not in known]
    report = _Analysis(base, head, old.snapshot(), added, new, config).run()
    for path in new.versions:
        if path in known and base[path] != head[path]:
            reason = "an existing migration was edited, and its changes were not analyzed"
            report.unread_migrations.append(Unresolved(location=Location(path, 1), reason=reason))
    return report


def check_migration(files: Mapping[str, bytes], path: str, config: Config) -> Report:
    """Analyze one migration against the code next to it."""
    registry = Registry(files)
    if path in registry.versions:
        position = registry.versions.index(path)
        before = registry.snapshot(registry.versions[position - 1]) if position else ProjectState()
    else:
        before = registry.snapshot()
    return _Analysis(None, files, before, [path], registry, config).run()


def check_added(
    files: Mapping[str, bytes],
    migrations: Mapping[str, bytes],
    config: Config,
    features: Features = ALL_FEATURES,
) -> Report:
    """Analyze new migrations against code that was not changed for them."""
    before = Registry(files).snapshot()
    combined = {**files, **migrations}
    registry = Registry(combined)
    added = [path for path in registry.versions if path in migrations]
    return _Analysis(None, combined, before, added, registry, config, features).run()


class _Analysis:
    def __init__(
        self,
        base: Mapping[str, bytes] | None,
        head: Mapping[str, bytes],
        before: ProjectState,
        added: list[str],
        registry: Registry,
        config: Config,
        features: Features = ALL_FEATURES,
    ) -> None:
        self.features = features
        self.base = base
        self.head = head
        self.before = before
        self.registry = registry
        self.config = config
        self.report = Report(migrations=added)
        self.graph: DependencyGraph[Node] = DependencyGraph()
        after = copy.deepcopy(before)
        parsed: list[tuple[ParsedMigration, str | None]] = []
        for path in added:
            migration = registry.parse(head[path], path, after)
            app = registry.label(path) if path.endswith(".py") else None
            parsed.append((migration, app))
            self.report.unread_migrations += migration.unresolved
        self.after = after
        self.targets = trace(before, parsed, after)

    def run(self) -> Report:
        if not self.targets:
            return self.report
        old = ProjectScanner(self.base, self.before.database) if self.base is not None else None
        new = ProjectScanner(self.head, self._database_with_removed_names(), self.features)
        self._keep_removed_names(new.index, old.index if old is not None else None)

        pattern = self._names(new.index, old.index if old is not None else None)
        head_paths = self._mentioning(self.head, pattern)
        head_scan = new.scan(head_paths)
        base_scan = old.scan(self._mentioning(self.base or {}, pattern)) if old else head_scan
        self.report.files_scanned = len(head_paths)
        self.report.unread_code = [
            item for item in head_scan.unresolved if not self.config.is_ignored(item.location.file)
        ]

        for target in self.targets:
            findings = self._judge(target, head_scan, base_scan)
            self.report.changes.append(
                ChangeReport(
                    label=target.label,
                    change=target.change,
                    findings=findings,
                    safe_path=safe_path(target)
                    if any(f.status is not Status.RESOLVED for f in findings)
                    else [],
                )
            )
        self._add_callers(new, head_scan, head_paths)
        return self.report

    # Putting removed names back

    def _database_with_removed_names(self) -> Database:
        database = copy.deepcopy(self.after.database)
        for target in self.targets:
            if not target.removes_a_name or not target.tables:
                continue
            original = self.before.database.tables.get(target.tables[0])
            if not target.is_column:
                for name in target.tables:
                    if name not in database.tables:
                        database.tables[name] = copy.deepcopy(original) or Table(complete=False)
            elif target.column is not None:
                known = original.columns.get(target.column) if original is not None else None
                for name in target.tables:
                    if name in database.tables:
                        columns = database.tables[name].columns
                        columns.setdefault(target.column, copy.copy(known) or Column())
        return database

    def _keep_removed_names(self, index: ModelIndex, old: ModelIndex | None) -> None:
        """Models first, so that fields can point at them."""
        targets = [t for t in self.targets if t.removes_a_name and t.models and t.app is not None]
        kept = []
        for target in targets:
            key = target.model_keys[0]
            if target.is_column or key in index.models:
                continue
            known = old.models.get(key) if old is not None else None
            table = target.tables[0] if target.tables else f"{key[0]}_{key[1]}"
            name = target.models[0]
            index.keep_model(
                known or ModelInfo(key=key, name=name, symbol=Symbol(name), table=table)
            )
            kept.append(key)
        for key in kept:
            for item in self._old_fields(key, old).values():
                index.keep_field(key, item)
        for target in targets:
            if not target.is_column or target.field is None:
                continue
            field_ = self._old_fields(target.model_keys[0], old).get(target.field)
            field_ = field_ or ModelField(target.field, target.column)
            for key in target.model_keys:
                if key not in index.models:
                    continue
                index.keep_field(key, field_)
                for symbol in index.models[key].chain:
                    # The field may have been declared on an abstract base, whose methods use it.
                    base = index.by_class.get(symbol.key)
                    if base is None or not base.abstract or old is None:
                        continue
                    before = old.models.get(base.key)
                    if before is not None and target.field in before.fields:
                        index.keep_field(base.key, field_)

    def _old_fields(self, key: tuple[str, str], old: ModelIndex | None) -> dict[str, ModelField]:
        if old is not None and key in old.models:
            return old.models[key].fields
        model = self.before.models.get(key)
        fields = {}
        for name, item in model.fields.items() if model is not None else ():
            target = None
            if item.target is not None:
                app, _, last = item.target.rpartition(".")
                target = (app.rpartition(".")[2] or key[0], last.lower())
            fields[name] = ModelField(
                name,
                item.column,
                target=item.target,
                target_model=target,
                many_to_many=item.many_to_many,
            )
        return fields

    # Choosing what to scan

    def _names(self, new: ModelIndex, old: ModelIndex | None) -> re.Pattern[bytes]:
        """Matches any file that could use a changed name.

        Every way of using a name contains it, or a name derived from it. A quick text search
        therefore rules out most files without missing a reference.
        """
        names: set[str] = set()
        for target in self.targets:
            names |= {name.rpartition(".")[2] for name in target.tables}
            names |= {name for name in (target.column, target.field) if name}
            if not target.is_column or not target.removes_a_name:
                names |= set(target.models)
            for index in (new, old):
                if index is None:
                    continue
                for key in target.model_keys:
                    names |= self._derived(index, key, target)
        words = sorted((n for n in names if n), key=lambda n: (-len(n), n))
        return re.compile(b"|".join(re.escape(w.encode()) for w in words), re.IGNORECASE)

    def _derived(self, index: ModelIndex, key: tuple[str, str], target: Target) -> set[str]:
        """Reverse accessors, and composite fields built on the changed column."""
        names = set()
        for model in index.models.values():
            for reverse in (model.reverse, model.reverse_query):
                for name, (owner, item) in reverse.items():
                    if owner == key and (not target.is_column or item.name == target.field):
                        names.add(name)
        if key in index.models and target.field is not None:
            fields = index.models[key].fields.values()
            names |= {item.name for item in fields if target.field in item.parts}
        return names

    def _mentioning(self, files: Mapping[str, bytes], pattern: re.Pattern[bytes]) -> list[str]:
        return [
            path
            for path, source in sorted(files.items())
            if is_application_code(path)
            and not self.config.is_ignored(path)
            and pattern.search(source)
        ]

    # Judging

    def _judge(self, target: Target, head: ProjectScan, base: ProjectScan) -> list[Finding]:
        in_head = [r for r in head.references if target.is_used_by(r)]
        if target.removes_a_name:
            findings = [self._breaking(target, reference) for reference in in_head]
            if self.base is not None:
                in_base = [r for r in base.references if target.is_used_by(r)]
                still_there = _Remaining(self.base, self.head, in_head)
                findings += [
                    self._finding(target, Status.RESOLVED, r, "only the old version uses this")
                    for r in in_base
                    if not still_there.includes(r)
                ]
                findings += self._deploy_risk(target, findings, in_base)
            return findings

        operation = target.change.operation
        if operation is Operation.CHANGE_TYPE:
            if _widens(target.change.old_type, target.change.new_type):
                return []
            old, new = target.change.old_type or "its old type", target.change.new_type or "another"
            message = f"uses a column that changes from {old} to {new}"
            return [
                self._finding(target, Status.UNRESOLVED, r, message)
                for r in in_head
                if r.access is not Access.DEFINE and _worth_checking(r)
            ]

        findings = []
        for reference in self._inserts_without(target, head):
            # Django includes every field of the model as the new code defines it.
            if reference.kind is ReferenceKind.SQL:
                message = f"inserts a row without {target.column}, which becomes required"
                findings.append(self._finding(target, Status.BREAKING, reference, message))
        if operation is Operation.SET_NOT_NULL:
            message = "writes to a column that no longer accepts NULL"
            findings += [
                self._finding(target, Status.UNRESOLVED, r, message)
                for r in in_head
                if r.access is Access.WRITE and _worth_checking(r)
            ]
        else:
            findings += self._deploy_risk(target, findings, self._inserts_without(target, base))
        return findings

    def _inserts_without(self, target: Target, scan: ProjectScan) -> list[Reference]:
        column = target.column
        return [
            r
            for r in scan.references
            if r.inserts is not None
            and r.table in target.tables
            and (column not in r.inserts or ALL_COLUMNS in r.inserts)
        ]

    def _breaking(self, target: Target, reference: Reference) -> Finding:
        kind = "table" if not target.is_column else "column"
        if reference.kind is not ReferenceKind.SQL:
            kind = "model" if not target.is_column else "field"
        verb = "is renamed" if "rename" in target.change.operation else "is removed"
        name = reference.field if target.is_column and reference.field else target.label
        if reference.table == ANY_TABLE:
            message = f"may use {target.label}, but the type of this value is unknown"
            return self._finding(target, Status.UNRESOLVED, reference, message)
        return self._finding(
            target, Status.BREAKING, reference, f"uses {kind} {name}, which {verb}"
        )

    def _deploy_risk(
        self, target: Target, findings: list[Finding], old_uses: Iterable[Reference]
    ) -> list[Finding]:
        """One finding per change, once the new code itself is fine."""
        if target.change.scope.value == "state":
            return []
        if any(f.status is Status.BREAKING and not f.in_tests for f in findings):
            return []
        uses = [r for r in old_uses if r.table != ANY_TABLE and not is_test(r.location.file)]
        if not uses:
            return []
        places = len({r.location for r in uses})
        first = min(uses, key=lambda r: (list(Confidence).index(r.confidence), r.location.file))
        fails = (
            f"the version running now uses {target.label} in {places} "
            f"place{'s' if places != 1 else ''}, and fails if the migration runs before it is "
            "replaced"
            if target.removes_a_name
            else f"the version running now adds rows without {target.column}, and fails if the "
            "migration runs before it is replaced"
        )
        risk = self._finding(target, Status.DEPLOY_ORDER_RISK, first, fails)
        return [replace(risk, location=target.change.location)]

    def _finding(
        self, target: Target, status: Status, reference: Reference, message: str
    ) -> Finding:
        in_tests = is_test(reference.location.file)
        return Finding(
            change=target.change,
            status=status,
            severity=self.config.rate(target.change.operation, status, in_tests=in_tests),
            confidence=reference.confidence,
            message=message,
            location=reference.location,
            reference=reference,
            path=self._path(target, reference),
            in_tests=in_tests,
        )

    # Explaining

    def _path(self, target: Target, reference: Reference) -> tuple[str, ...]:
        """Add what connects the change to the code, and read the explanation off the graph."""
        kind = "column" if target.is_column else "table"
        start = Node(kind, target.label)
        place = Node("line", f"{reference.location.file}:{reference.location.line}")
        steps = [start]
        if reference.kind is not ReferenceKind.SQL and reference.table != ANY_TABLE:
            model = reference.model or reference.table
            name = f"{model}.{reference.field}" if reference.field else model
            steps.append(Node("field" if reference.field else "model", name))
        if reference.symbol is not None:
            steps.append(function_node(reference.location.file, reference.symbol))
        steps.append(place)
        for used, user in itertools.pairwise(steps):
            self.graph.add_edge(used, user)
        return tuple(str(node) for node in self.graph.path(start, place) or steps)

    def _add_callers(self, scanner: ProjectScanner, scan: ProjectScan, done: list[str]) -> None:
        """Follow calls outward from the broken functions, reading more files as needed."""
        depth = self.config.call_depth
        broken = {
            function_node(f.location.file, f.reference.symbol)
            for f in self.report.findings
            if f.status is Status.BREAKING and f.reference is not None and f.reference.symbol
        }
        if not broken or not depth:
            return
        calls: DependencyGraph[Node] = DependencyGraph()
        seen = set(done)
        uses = scan.uses
        frontier = broken
        for level in range(depth):
            names = {node.name.rpartition(".")[2].rpartition("::")[2] for node in frontier}
            words = b"|".join(re.escape(name.encode()) for name in sorted(names))
            pattern = re.compile(rb"\b(?:" + words + rb")\b")
            more = [p for p in self._mentioning(self.head, pattern) if p not in seen]
            if len(seen) + len(more) > _MAX_CALLER_FILES + len(done):
                break
            seen.update(more)
            uses = [*uses, *scanner.scan(more).uses]
            for use in uses:
                if use.symbol is not None and not is_test(use.location.file):
                    calls.add_edge(
                        function_node(use.target_file, use.target),
                        function_node(use.location.file, use.symbol),
                    )
            frontier = {n for b in broken for n in calls.affected(b, level + 1)} - broken
            if not frontier:
                break
        for change in self.report.changes:
            change.findings = [replace(f, callers=self._callers(calls, f)) for f in change.findings]

    def _callers(self, calls: DependencyGraph[Node], finding: Finding) -> tuple[str, ...]:
        if finding.status is not Status.BREAKING or finding.reference is None:
            return ()
        symbol = finding.reference.symbol
        if symbol is None:
            return ()
        start = function_node(finding.location.file, symbol)
        reached = calls.affected(start, self.config.call_depth)
        return tuple(
            node.name for node, _ in sorted(reached.items(), key=lambda i: (i[1], str(i[0])))
        )


class _Remaining:
    """Matches uses in the old code with uses still present in the new code.

    A use that only moved, or whose line changed in some other way, is the same use. Counting
    it as resolved as well would report it twice.
    """

    def __init__(
        self, base: Mapping[str, bytes], head: Mapping[str, bytes], uses: list[Reference]
    ) -> None:
        self.base, self.head = base, head
        self.places: dict[str, set[int]] = {}
        for use in uses:
            self.places.setdefault(use.location.file, set()).add(use.location.line)
        self.blocks: dict[str, list[tuple[str, int, int, int, int]]] = {}

    def includes(self, use: Reference) -> bool:
        path, line = use.location.file, use.location.line - 1
        places = self.places.get(path)
        if not places:
            return False
        if path not in self.blocks:
            old, new = self.base[path].split(b"\n"), self.head[path].split(b"\n")
            matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
            self.blocks[path] = [tuple(block) for block in matcher.get_opcodes()]  # type: ignore[misc]
        for tag, old_start, old_end, new_start, new_end in self.blocks[path]:
            if old_start <= line < old_end:
                if tag == "equal":
                    return new_start + line - old_start + 1 in places
                return any(new_start < place <= new_end for place in places)
        return False


def _worth_checking(reference: Reference) -> bool:
    """Questions for a person are only worth asking about known, non-test code."""
    return reference.table != ANY_TABLE and not is_test(reference.location.file)


def function_node(path: str, symbol: str) -> Node:
    return Node("function", f"{path}::{symbol}")


def is_test(path: str) -> bool:
    parts = PurePosixPath(path)
    return (
        bool({"test", "tests", "testing"} & set(parts.parts[:-1]))
        or parts.name in ("tests.py", "conftest.py")
        or parts.stem.startswith("test_")
        or parts.stem.endswith("_test")
    )


_LENGTH = re.compile(r"(?:VARCHAR|CHARACTER VARYING)(?:\((\d+)\))?", re.IGNORECASE)
_INTEGERS = ["SMALLINT", "INT", "BIGINT"]


def _widens(old: str | None, new: str | None) -> bool:
    """Whether every old value still fits and reads back the same."""
    if old is None or new is None:
        return False
    before, after = old.upper(), new.upper()
    if before == after:
        return True
    if before in _INTEGERS and after in _INTEGERS:
        return _INTEGERS.index(before) < _INTEGERS.index(after)
    first, second = _LENGTH.fullmatch(before), _LENGTH.fullmatch(after)
    if first and after == "TEXT":
        return True
    if first and second:
        return second[1] is None or (first[1] is not None and int(first[1]) <= int(second[1]))
    return False
