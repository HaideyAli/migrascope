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
    Scope,
    Unresolved,
)
from migrascope.graph.graph import DependencyGraph
from migrascope.scanners.cache import ScanCache
from migrascope.scanners.python.models import ModelField, ModelIndex, ModelInfo
from migrascope.scanners.python.project import Symbol
from migrascope.scanners.scan import (
    ProjectScan,
    ProjectScanner,
    is_application_code,
    is_installed,
)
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
    # None for findings about the migration itself.
    reference: Reference | None
    # From the changed thing to the code, as in: column, field, function, place.
    path: tuple[str, ...]
    in_tests: bool = False
    # Functions that reach this one through calls, nearest first.
    callers: tuple[str, ...] = ()
    # Another change to the same thing already reports this line, so it is not counted again.
    repeated: bool = False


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
    # Files that never mention a changed name. A name built at run time there would be missed.
    files_skipped: int = 0

    @property
    def findings(self) -> list[Finding]:
        return [finding for change in self.changes for finding in change.findings]

    def count(self, status: Status) -> int:
        return sum(f.status is status and not f.repeated for f in self.findings)

    @property
    def verdict(self) -> str:
        if self.count(Status.BREAKING):
            return "breaking"
        if self.count(Status.DEPLOY_ORDER_RISK):
            return "deploy_order_risk"
        crashed = any(item.reason.startswith("internal error") for item in self.unread_code)
        if self.count(Status.UNRESOLVED) or self.unread_migrations or crashed:
            return "needs_review"
        return "ok"

    def fails(self, config: Config) -> bool:
        if config.fail_on in set(Severity):
            failing_severities = list(Severity)[
                : list(Severity).index(Severity(config.fail_on)) + 1
            ]
            return any(
                f.severity in failing_severities
                for f in self.findings
                if f.status is not Status.RESOLVED and not f.repeated
            )
        failing = {"breaking": ("breaking",), "risk": ("breaking", "deploy_order_risk")}
        return self.verdict in failing.get(config.fail_on, ())


def compare(
    base: Mapping[str, bytes],
    head: Mapping[str, bytes],
    config: Config,
    cache: ScanCache | None = None,
) -> Report:
    """Analyze the migrations that ``head`` adds to ``base``."""
    installed = [path for path in head if is_installed(path)]
    base, head = _own(base), _own(head)
    old, new = Registry(base, cache), Registry(head, cache)
    known = set(old.versions)
    added = [path for path in new.versions if path not in known]
    report = _Analysis(base, head, old.snapshot(), added, new, config, cache=cache).run()
    unread = [
        (path, "an existing migration was edited, and its changes were not analyzed")
        for path in new.versions
        if path in known and base[path] != head[path]
    ]
    unread += [
        (path, "a migration was deleted, and what it did to the database was not checked")
        for path in old.versions
        if path not in head
        and (old.label(path), PurePosixPath(path).stem) not in new.replaced
        and path.endswith(".py")
    ]
    for path in sorted(set(head) - set(base)):
        outside = path.endswith(".py") and "migrations" not in PurePosixPath(path).parts[:-1]
        if outside and _MIGRATION_CLASS.search(head[path]):
            unread.append((path, "looks like a migration outside a migrations folder"))
    report.unread_migrations += [
        Unresolved(location=Location(path, 1), reason=reason) for path, reason in unread
    ]
    report.unread_migrations += [
        problem for problem in new.problems if problem.location.file not in base
    ]
    return _mention_installed(report, installed)


def check_migration(
    files: Mapping[str, bytes], path: str, config: Config, cache: ScanCache | None = None
) -> Report:
    """Analyze one migration against the code next to it."""
    installed = [name for name in files if is_installed(name)]
    files = _own(files)
    registry = Registry(files, cache)
    if path in registry.versions:
        position = registry.versions.index(path)
        before = registry.snapshot(registry.versions[position - 1]) if position else ProjectState()
    else:
        before = registry.snapshot()
    report = _Analysis(None, files, before, [path], registry, config, cache=cache).run()
    return _mention_installed(report, installed)


def check_added(
    files: Mapping[str, bytes],
    migrations: Mapping[str, bytes],
    config: Config,
    features: Features = ALL_FEATURES,
) -> Report:
    """Analyze new migrations against code that was not changed for them."""
    installed = [name for name in files if is_installed(name)]
    files = _own(files)
    before = Registry(files).snapshot()
    combined = {**files, **migrations}
    registry = Registry(combined)
    added = [path for path in registry.versions if path in migrations]
    report = _Analysis(None, combined, before, added, registry, config, features).run()
    return _mention_installed(report, installed)


def _own(files: Mapping[str, bytes]) -> Mapping[str, bytes]:
    return {path: source for path, source in files.items() if not is_installed(path)}


def _mention_installed(report: Report, installed: list[str]) -> Report:
    if installed:
        reason = f"{len(installed)} files of installed packages were not analyzed"
        report.unread_code.append(Unresolved(location=Location(installed[0], 1), reason=reason))
    return report


_MIGRATION_CLASS = re.compile(rb"^class Migration\([^)]*Migration\)", re.MULTILINE)
# These list many names, and nothing reads a field name from them.
_NOT_CONSTANTS = {"__all__", "urlpatterns"}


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
        cache: ScanCache | None = None,
    ) -> None:
        self.features = features
        self.cache = cache
        self.base = base
        self.head = head
        self.before = before
        self.registry = registry
        self.config = config
        self.report = Report(migrations=added)
        self.graph: DependencyGraph[Node] = DependencyGraph()
        after = before.copy()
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
        old = None
        if self.base is not None:
            old = ProjectScanner(self.base, self.before.database, cache=self.cache)
        database = self._database_with_removed_names()
        new = ProjectScanner(self.head, database, self.features, self.cache)
        self._keep_removed_names(new.index, old.index if old is not None else None)

        pattern = self._names(new.index, old.index if old is not None else None)
        head_paths = self._paths(new, pattern)
        head_scan = new.scan(head_paths)
        base_scan = old.scan(self._paths(old, pattern)) if old else head_scan
        for scan in (head_scan, base_scan):
            # A list of names can be written in a file that is not checked itself.
            scan.references = [
                r
                for r in scan.references
                if is_application_code(r.location.file) and not self._is_ignored(r.location.file)
            ]
        self.new_index, self.old_index = new.index, (old or new).index
        self.report.files_scanned = len(head_paths)
        readable = [p for p in self.head if is_application_code(p) and not self._is_ignored(p)]
        self.report.files_skipped = len(readable) - len(head_paths)
        self.report.unread_code = [
            item for item in head_scan.unresolved if not self._is_ignored(item.location.file)
        ]

        seen: set[tuple[str, Location, Status]] = set()
        for target in self.targets:
            findings = []
            for finding in self._judge(target, head_scan, base_scan):
                key = (target.label, finding.location, finding.status)
                repeated = finding.reference is not None and key in seen
                findings.append(replace(finding, repeated=repeated) if repeated else finding)
            seen |= {(target.label, f.location, f.status) for f in findings}
            if target.short_lived and not findings:
                continue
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
        database = self.after.database.copy()
        for target in self.targets:
            for name in target.join_tables:
                database.tables[name] = self.before.database.tables[name].copy()
            if not target.removes_a_name or not target.tables:
                continue
            original = self.before.database.tables.get(target.tables[0])
            if not target.is_column:
                for name in target.tables:
                    if name not in database.tables:
                        database.tables[name] = (
                            original.copy() if original else Table(complete=False)
                        )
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
        self.gone_models = set(kept)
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
                    if base is None or not base.abstract:
                        continue
                    if old is None:
                        index.keep_field(base.key, field_)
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
                related_name=item.related_name,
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
            names |= {name.rpartition(".")[2] for name in (*target.tables, *target.join_tables)}
            names |= {name for name in (target.column, target.field) if name}
            if not target.is_column or _concerns_inserts(target):
                names |= set(target.models)
            for index in (new, old):
                if index is None:
                    continue
                for key in target.model_keys:
                    names |= self._derived(index, key, target, {target.field})
                names |= self._behind_the_table(index, target)
        words = sorted((n for n in names if n), key=lambda n: (-len(n), n))
        return re.compile(b"|".join(re.escape(w.encode()) for w in words), re.IGNORECASE)

    def _behind_the_table(self, index: ModelIndex, target: Target) -> set[str]:
        """What Python calls a table or column that raw SQL changes."""
        names = set()
        for key, model in index.models.items():
            if model.abstract or model.table not in target.tables:
                continue
            if not target.is_column:
                names |= {model.name} | self._derived(index, key, target, set())
                continue
            fields = {f.name for f in model.fields.values() if f.column == target.column}
            names |= fields | self._derived(index, key, target, set(fields))
        return names

    def _derived(
        self, index: ModelIndex, key: tuple[str, str], target: Target, changed: set[str | None]
    ) -> set[str]:
        """Reverse accessors, and composite fields built on the changed column."""
        names = set()
        for model in index.models.values():
            for reverse in (model.reverse, model.reverse_query):
                for name, (owner, item) in reverse.items():
                    if owner == key and (
                        not target.is_column or item.name in changed or _concerns_inserts(target)
                    ):
                        names.add(name)
        if key in index.models:
            fields = index.models[key].fields.values()
            names |= {item.name for item in fields if not changed.isdisjoint(item.parts)}
        return names

    def _paths(self, scanner: ProjectScanner, pattern: re.Pattern[bytes]) -> list[str]:
        """Files that mention a changed name, directly or through an imported constant."""
        files, project = scanner.files, scanner.index.project
        paths = set(self._mentioning(files, pattern))
        # A manager can create rows without ever naming its model.
        concerned = {key for t in self.targets if _concerns_inserts(t) for key in t.model_keys}
        for (path, _), models in scanner.index.query_classes.items():
            if not concerned.isdisjoint(models) and not self._is_ignored(path):
                paths.add(path)
        fresh = paths
        while fresh:
            named: dict[str, set[str]] = {}
            for path in fresh:
                if not path.endswith(".py"):
                    continue
                module = project.module(path)
                for name, node in module.definitions.items():
                    value = node.child_by_field_name("right")
                    if node.type != "assignment" or value is None or name in _NOT_CONSTANTS:
                        continue
                    if pattern.search(value.text or b""):
                        named.setdefault(module.name.rpartition(".")[2], set()).add(name)
            found: set[str] = set()
            for module_name, constants in named.items():
                words = b"|".join(re.escape(name.encode()) for name in sorted(constants))
                uses = self._mentioning(files, re.compile(rb"\b(?:" + words + rb")\b"))
                imports = re.compile(rb"\b" + re.escape(module_name.encode()) + rb"\b")
                found |= {path for path in uses if imports.search(files[path])}
            fresh = found - paths
            paths |= fresh
        return sorted(paths)

    def _mentioning(self, files: Mapping[str, bytes], pattern: re.Pattern[bytes]) -> list[str]:
        return [
            path
            for path, source in sorted(files.items())
            if is_application_code(path) and not self._is_ignored(path) and pattern.search(source)
        ]

    def _is_ignored(self, path: str) -> bool:
        return self.config.is_ignored(path)

    # Judging

    def _judge(self, target: Target, head: ProjectScan, base: ProjectScan) -> list[Finding]:
        in_head = [r for r in head.references if target.is_used_by(r)]
        in_base = [r for r in base.references if target.is_used_by(r)]
        everything = in_head
        if target.removes_a_name and not target.is_column:
            defined = any(key not in self.gone_models for key in target.model_keys[:1])
            in_head, in_base = _once(in_head, defined), _once(in_base, defined)
        if target.removes_a_name:
            findings = [self._breaking(target, reference) for reference in in_head]
            findings += self._left_required(target, head)
            if self.base is not None:
                still_there = _Remaining(self.base, self.head, everything)
                findings += [
                    self._finding(target, Status.RESOLVED, r, "only the old version uses this")
                    for r in in_base
                    if not still_there.includes(r)
                ]
                if target.gone_from_database:
                    uses = f"uses {target.label}"
                    findings += self._deploy_risk(target, findings, in_base, uses)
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

        findings = [
            self._omitted(target, r) for r in self._inserts_without(target, head, self.new_index)
        ]
        if operation is Operation.SET_NOT_NULL:
            for r in in_head:
                if r.access is not Access.WRITE or not _worth_checking(r):
                    continue
                if self._writes_none(target, self.head, r):
                    message = "writes None to a column that no longer accepts NULL"
                    findings.append(self._finding(target, Status.BREAKING, r, message))
                else:
                    message = "writes to a column that no longer accepts NULL"
                    findings.append(self._finding(target, Status.UNRESOLVED, r, message))
        old_files = self.base if self.base is not None else self.head
        failing = self._inserts_without(target, base, self.old_index)
        fails = f"adds rows without {target.column}"
        if operation is Operation.SET_NOT_NULL:
            failing += [
                r
                for r in in_base
                if r.access is Access.WRITE and self._writes_none(target, old_files, r)
            ]
            fails = f"can write NULL to {target.column}"
        risk = self._deploy_risk(target, findings, failing, fails)
        if not risk and not failing and operation is Operation.ADD_REQUIRED_COLUMN:
            risk = [
                self._about_migration(
                    target,
                    Status.DEPLOY_ORDER_RISK,
                    f"the version running now does not know {target.column}, so any row it adds "
                    "after the migration fails. No code that adds rows was found, but forms and "
                    "serializers can do it too",
                )
            ]
        return findings + risk

    def _left_required(self, target: Target, head: ProjectScan) -> list[Finding]:
        """Django forgets a column that the database still insists on."""
        if not target.left_required:
            return []
        message = f"adds a row without {target.column}, which the database still requires"
        found = [
            self._finding(target, Status.BREAKING, r, message)
            for r in head.references
            if r.inserts is not None and r.table in target.tables and target.column not in r.inserts
        ]
        return found or [
            self._about_migration(
                target,
                Status.UNRESOLVED,
                f"{target.column} stays NOT NULL in the database but the new code cannot set it, "
                "so adding a row fails. No code that adds rows was found",
            )
        ]

    def _inserts_without(
        self, target: Target, scan: ProjectScan, index: ModelIndex
    ) -> list[Reference]:
        """Inserts that leave the column out, unless the model is known to fill it in."""
        column = target.column
        found = [
            r
            for r in scan.references
            if r.inserts is not None
            and r.table in target.tables
            and (column not in r.inserts or ALL_COLUMNS in r.inserts)
        ]
        known = [index.field(key, target.field or "") for key in target.model_keys]
        if any(item is not None and item[1].has_default for item in known):
            found = [r for r in found if r.kind is ReferenceKind.SQL]
        return found

    def _omitted(self, target: Target, reference: Reference) -> Finding:
        if reference.kind is ReferenceKind.SQL:
            message = f"inserts a row without {target.column}, which becomes required"
            return self._finding(target, Status.BREAKING, reference, message)
        # Django sends NULL, or an empty string for text, unless the code sets it before saving.
        message = (
            f"creates a row without {target.field or target.column}, which becomes required and "
            "has no default in the model"
        )
        return self._finding(target, Status.UNRESOLVED, reference, message)

    @staticmethod
    def _writes_none(target: Target, files: Mapping[str, bytes], reference: Reference) -> bool:
        lines = files[reference.location.file].split(b"\n")
        name = re.escape((target.field or target.column or "").encode())
        written = rb"\b" + name + rb"[\"']?\s*[=:]\s*(?:None|NULL)\b"
        return bool(re.search(written, lines[reference.location.line - 1], re.IGNORECASE))

    def _breaking(self, target: Target, reference: Reference) -> Finding:
        kind = "table" if not target.is_column else "column"
        if reference.kind is not ReferenceKind.SQL:
            kind = "model" if not target.is_column else "field"
        if reference.table in target.join_tables:
            message = f"uses table {reference.table}, which disappears with {target.label}"
            return self._finding(target, Status.BREAKING, reference, message)
        verb = "is renamed" if "rename" in target.change.operation else "is removed"
        name = reference.field if target.is_column and reference.field else target.label
        if reference.table == ANY_TABLE:
            message = f"may use {target.label}, but the type of this value is unknown"
            return self._finding(target, Status.UNRESOLVED, reference, message)
        if reference.access is Access.DEFINE and target.change.scope is Scope.STATE:
            message = f"still defines {target.label}, although Django no longer tracks it"
            return self._finding(target, Status.UNRESOLVED, reference, message)
        if target.reused:
            message = f"uses {kind} {name}, a name that stands for something else afterwards"
            return self._finding(target, Status.UNRESOLVED, reference, message)
        return self._finding(
            target, Status.BREAKING, reference, f"uses {kind} {name}, which {verb}"
        )

    def _deploy_risk(
        self,
        target: Target,
        findings: list[Finding],
        old_uses: Iterable[Reference],
        what: str,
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
        where = f"{places} place{'s' if places != 1 else ''}"
        fails = (
            f"the version running now {what} in {where}, and fails if the migration runs before "
            "it is replaced"
        )
        risk = self._finding(target, Status.DEPLOY_ORDER_RISK, first, fails)
        return [replace(risk, location=target.change.location)]

    def _about_migration(self, target: Target, status: Status, message: str) -> Finding:
        return Finding(
            change=target.change,
            status=status,
            severity=self.config.rate(target.change.operation, status, in_tests=False),
            confidence=Confidence.MEDIUM,
            message=message,
            location=target.change.location,
            reference=None,
            path=(str(Node("column", target.label)),),
        )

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


# Naming a model this way works for as long as its class is defined, with or without a table.
_NEEDS_ONLY_THE_CLASS = {"imported model", "type annotation", "exception class"}


def _once(references: list[Reference], class_defined: bool) -> list[Reference]:
    """Uses of a table that goes away, without repeating what the same query already says.

    ``Model.objects.filter(a=1, b=2)`` breaks once, not once for every field it names. The same
    goes for a class body: the class is what has to change.
    """

    def names_table(r: Reference) -> bool:
        return r.field is None and r.resolution != "runs a query"

    if class_defined:
        references = [r for r in references if r.resolution not in _NEEDS_ONLY_THE_CLASS]
    named = {(r.location.file, at) for r in references if names_table(r) for at in r.expressions}
    classes = {
        (r.location.file, (r.model or "").partition(".")[2])
        for r in references
        if r.access is Access.DEFINE and names_table(r)
    }
    return [
        r
        for r in references
        if r.kind is ReferenceKind.SQL
        or names_table(r)
        or not (
            r.access is Access.DEFINE
            or any((r.location.file, at) in named for at in r.expressions)
            or (r.location.file, (r.symbol or "").partition(".")[0]) in classes
        )
    ]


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
        # Lines still in use in files the old version did not have, to recognize a moved file.
        self.elsewhere = {
            head[path].split(b"\n")[number - 1].strip()
            for path, numbers in self.places.items()
            if path not in base
            for number in numbers
        }

    def includes(self, use: Reference) -> bool:
        path, line = use.location.file, use.location.line - 1
        if path not in self.head:
            return self.base[path].split(b"\n")[line].strip() in self.elsewhere
        places = self.places.get(path)
        if not places:
            return False
        if path not in self.blocks:
            old, new = self.base[path].split(b"\n"), self.head[path].split(b"\n")
            # Exact matching takes quadratic time, which is too slow for very long files.
            exact = len(old) * len(new) < 10_000_000
            matcher = difflib.SequenceMatcher(None, old, new, autojunk=not exact)
            self.blocks[path] = [tuple(block) for block in matcher.get_opcodes()]  # type: ignore[misc]
        for tag, old_start, old_end, new_start, new_end in self.blocks[path]:
            if old_start <= line < old_end:
                if tag == "equal":
                    return new_start + line - old_start + 1 in places
                return any(new_start < place <= new_end for place in places)
        return False


def _concerns_inserts(target: Target) -> bool:
    """Whether code that adds a row matters even if it never names the column."""
    return not target.removes_a_name or target.left_required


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


_TYPE = re.compile(r"([\w ]+?)\s*(?:\((?:MAX_LENGTH=)?(\d+)\))?")
# Each list goes from narrow to wide.
_NUMBERS = [
    ["SMALLINT", "INT", "BIGINT"],
    ["SMALLINTEGERFIELD", "INTEGERFIELD", "BIGINTEGERFIELD"],
    ["POSITIVESMALLINTEGERFIELD", "POSITIVEINTEGERFIELD", "POSITIVEBIGINTEGERFIELD"],
    ["POSITIVESMALLINTEGERFIELD", "SMALLINTEGERFIELD", "INTEGERFIELD", "BIGINTEGERFIELD"],
    ["POSITIVEINTEGERFIELD", "INTEGERFIELD", "BIGINTEGERFIELD"],
    ["POSITIVEBIGINTEGERFIELD", "BIGINTEGERFIELD"],
    ["SMALLAUTOFIELD", "AUTOFIELD", "BIGAUTOFIELD"],
]
# Text types with a length limit, and the limit used when none is written.
_LIMITED: dict[str, int | None] = {
    "VARCHAR": None,
    "CHARACTER VARYING": None,
    "CHARFIELD": None,
    "SLUGFIELD": 50,
    "URLFIELD": 200,
    "EMAILFIELD": 254,
}


def _widens(old: str | None, new: str | None) -> bool:
    """Whether every old value still fits and reads back the same."""
    if old is None or new is None:
        return False
    if old.upper() == new.upper():
        return True
    first, second = _TYPE.fullmatch(old.upper()), _TYPE.fullmatch(new.upper())
    if first is None or second is None:
        return False
    for order in _NUMBERS:
        if first[1] in order and second[1] in order:
            return order.index(first[1]) < order.index(second[1])
    if first[1] not in _LIMITED:
        return False
    if second[1] in ("TEXT", "TEXTFIELD"):
        return True
    if second[1] not in _LIMITED:
        return False
    before = int(first[2]) if first[2] else _LIMITED[first[1]]
    after = int(second[2]) if second[2] else _LIMITED[second[1]]
    return after is None or (before is not None and before <= after)
