"""Scan a whole project: every Python and SQL file against the schema its migrations build."""

from __future__ import annotations

import gc
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from migrascope.core.features import ALL_FEATURES, Features
from migrascope.core.types import Location, Reference, Unresolved, Use
from migrascope.scanners.cache import CachedResults, ScanCache
from migrascope.scanners.python.models import ModelIndex
from migrascope.scanners.python.project import Project
from migrascope.scanners.python.scanner import FileScan, PythonScanner
from migrascope.scanners.sql import scan_sql
from migrascope.scanners.watch import Reads, Watched
from migrascope.schema.state import Database


@dataclass(slots=True)
class ProjectScan:
    references: list[Reference] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)
    uses: list[Use] = field(default_factory=list)


def is_application_code(path: str) -> bool:
    """Migrations describe the schema, and old ones are never affected by a new one."""
    parts = PurePosixPath(path)
    return parts.suffix in (".py", ".sql") and "migrations" not in parts.parts[:-1]


def is_installed(path: str) -> bool:
    """Code of installed packages, which some projects commit with their virtual environment.

    A copy of Django in the project would also be mistaken for the project's own classes.
    """
    return not {"site-packages", "dist-packages", "node_modules"}.isdisjoint(path.split("/"))


# Bytes of source to have in memory as syntax trees at one time, about half a gigabyte's worth.
_MAX_LOADED = 10_000_000


class ProjectScanner:
    """Scans files of one project on demand. Types always come from the whole project."""

    def __init__(
        self,
        files: Mapping[str, bytes],
        database: Database,
        features: Features = ALL_FEATURES,
        cache: ScanCache | None = None,
    ) -> None:
        self.files = files
        self.features = features
        project = Project(files)
        tables = database.tables if features.schema else {}
        self.database = Database(Watched("table", project.recorder, tables))
        self.index = ModelIndex(project)
        # Long expressions nest deeply in the syntax tree, and each level takes several calls.
        sys.setrecursionlimit(max(sys.getrecursionlimit(), 10_000))
        # Model definitions are always read in full. The switches only affect how code is read.
        reading = project if features == ALL_FEATURES else Project(files, features)
        self._python = PythonScanner(reading, self.index, self.database)
        self._recorder = project.recorder
        # The index refers to the classes it was built from.
        reading.keep_loaded()
        # Saved results are only for the complete analysis.
        self._cache = cache if features == ALL_FEATURES else None

    def scan(self, paths: Iterable[str] | None = None) -> ProjectScan:
        # Syntax trees and answers stay alive for the whole scan, so looking through them for
        # garbage again and again finds nothing.
        collecting = gc.isenabled()
        gc.disable()
        try:
            return self._scan(sorted(self.files if paths is None else paths))
        finally:
            if collecting:
                gc.enable()

    def _scan(self, paths: list[str]) -> ProjectScan:
        result = ProjectScan()
        saved = None
        if self._cache is not None:
            # Models may have been added to the index since the last call.
            saved = CachedResults(self._cache, self.files, self._python, self.database)
        for path in paths:
            if not is_application_code(path):
                continue
            try:
                found = saved.get(path) if saved is not None else None
                if found is None:
                    reads = self._recorder.current = Reads() if saved is not None else None
                    found = self._scan_file(path)
                    if saved is not None and reads is not None:
                        saved.put(path, found, reads)
                result.references += found.references
                result.unresolved += found.unresolved
                result.uses += found.uses
            except Exception as error:
                # One file must not end the scan, and must not look like a clean file either.
                reason = f"internal error, file not analyzed: {type(error).__name__}"
                result.unresolved.append(Unresolved(location=Location(path, 1), reason=reason))
            finally:
                self._recorder.current = None
            if self._python.project.loaded > _MAX_LOADED:
                self._python.forget()
        return result

    def _scan_file(self, path: str) -> FileScan:
        if not path.endswith(".sql"):
            return self._python.scan(path)
        text = self.files[path].decode("utf-8-sig", errors="replace")
        found = scan_sql(text, path, self.database, aliases=self.features.aliases)
        return FileScan(found.references, found.unresolved)


def scan_project(
    files: Mapping[str, bytes],
    database: Database,
    paths: Iterable[str] | None = None,
    cache: ScanCache | None = None,
) -> ProjectScan:
    return ProjectScanner(files, database, cache=cache).scan(paths)
