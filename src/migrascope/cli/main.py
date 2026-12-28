"""Command-line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from migrascope.migrations.django import parse_django
from migrascope.migrations.sql import parse_sql


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="migrascope")
    commands = parser.add_subparsers(dest="command", required=True)
    parse = commands.add_parser("parse", help="print the schema changes in one migration as JSON")
    parse.add_argument("migration", type=Path, help="a .sql file or a Django migration")
    parse.add_argument("--app-label", help="Django app label, if it differs from the directory")
    options = parser.parse_args(argv)
    return _parse(options.migration, options.app_label)


def _parse(path: Path, app_label: str | None) -> int:
    if path.suffix not in (".sql", ".py"):
        print(f"migrascope: unsupported file type: {path}", file=sys.stderr)
        return 2
    try:
        source = path.read_bytes()
    except OSError as error:
        print(f"migrascope: cannot read {path}: {error.strerror}", file=sys.stderr)
        return 2
    if path.suffix == ".sql":
        result = parse_sql(source.decode("utf-8-sig", errors="replace"), path.as_posix())
    else:
        # Resolved so that a bare filename still yields the app directory.
        label = app_label or path.resolve().parent.parent.name
        result = parse_django(source, path.as_posix(), app_label=label)
    print(json.dumps(result.to_dict(), indent=2))
    return 0
