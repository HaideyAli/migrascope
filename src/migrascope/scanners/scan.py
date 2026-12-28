"""Scan a whole project: every Python and SQL file against the schema its migrations build."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from migrascope.core.types import Location, Reference, Unresolved
from migrascope.scanners.python.models import ModelIndex
from migrascope.scanners.python.project import Project
from migrascope.scanners.python.scanner import PythonScanner
from migrascope.scanners.sql import scan_sql
from migrascope.schema.state import Database


@dataclass(slots=True)
class ProjectScan:
    references: list[Reference] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)


def is_application_code(path: str) -> bool:
    """Migrations describe the schema, and old ones are never affected by a new one."""
    parts = PurePosixPath(path)
    return parts.suffix in (".py", ".sql") and "migrations" not in parts.parts[:-1]


def scan_project(
    files: Mapping[str, bytes], database: Database, paths: Iterable[str] | None = None
) -> ProjectScan:
    """Scan ``paths``, or everything. Types are resolved against all of ``files`` either way."""
    project = Project(files)
    python = PythonScanner(project, ModelIndex(project), database)
    result = ProjectScan()
    for path in sorted(files if paths is None else paths):
        if not is_application_code(path):
            continue
        try:
            if path.endswith(".sql"):
                text = files[path].decode("utf-8-sig", errors="replace")
                sql = scan_sql(text, path, database)
                result.references += sql.references
                result.unresolved += sql.unresolved
            else:
                found = python.scan(path)
                result.references += found.references
                result.unresolved += found.unresolved
        except Exception as error:
            # One file must not end the scan, and must not look like a clean file either.
            reason = f"internal error, file not analyzed: {type(error).__name__}"
            result.unresolved.append(Unresolved(location=Location(path, 1), reason=reason))
    return result
