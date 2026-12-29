"""Command-line entry point.

Exit codes: 0 when nothing fails the check, 1 when something does, 2 when the analysis could
not run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import traceback
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from migrascope.analysis.engine import Report, check_migration, compare
from migrascope.config import FAIL_ON, FILE_NAME, TEMPLATE, Config, ConfigError, load_config
from migrascope.core.git import GitError, merge_base, read_commit, read_directory, resolve
from migrascope.migrations.django import parse_django
from migrascope.migrations.sql import parse_sql
from migrascope.reports.render import to_annotations, to_json, to_markdown, to_text
from migrascope.reports.sarif import to_sarif
from migrascope.scanners.cache import ScanCache
from migrascope.scanners.scan import ProjectScan, is_application_code, is_installed, scan_project
from migrascope.schema.registry import Registry


class UsageError(Exception):
    pass


def main(argv: Sequence[str] | None = None) -> int:
    # A Windows console may use an encoding that cannot print every character in the code.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    options = _parser().parse_args(argv)
    try:
        result: int = options.run(options)
        return result
    except (UsageError, GitError, ConfigError) as error:
        print(f"migrascope: {error}", file=sys.stderr)
        return 2
    except Exception:
        # Exit code 1 means a migration breaks something, so a crash must not look like that.
        traceback.print_exc()
        print("migrascope: internal error, nothing was checked", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrascope",
        description="Finds application code that a database migration would break.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    project = argparse.ArgumentParser(add_help=False)
    project.add_argument(
        "--project", type=Path, default=Path(), help="project directory (default: this one)"
    )
    # Not kept inside the project, where a pull request could supply one with false results.
    project.add_argument(
        "--cache", type=Path, metavar="DIR", help="keep results here (default: a user folder)"
    )
    project.add_argument(
        "--no-cache", action="store_true", help="scan everything again, and keep nothing"
    )
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    output.add_argument("--summary", type=Path, help="also append a Markdown report to this file")
    output.add_argument("--sarif", type=Path, help="also write the findings as SARIF to this file")
    output.add_argument(
        "--fail-on",
        choices=FAIL_ON,
        help=f"what makes the check fail (default: fail_on in {FILE_NAME}, or breaking)",
    )
    output.add_argument(
        "--annotations", action="store_true", help="also print GitHub workflow annotations"
    )

    command = commands.add_parser("init", parents=[project], help=f"write a default {FILE_NAME}")
    command.set_defaults(run=_init)

    command = commands.add_parser(
        "index", parents=[project], help="scan the whole project and print what was found"
    )
    command.set_defaults(run=_index)

    command = commands.add_parser(
        "analyze", parents=[project, output], help="check one migration against the current code"
    )
    command.add_argument("--migration", type=Path, required=True)
    command.set_defaults(run=_analyze)

    command = commands.add_parser(
        "diff", parents=[project, output], help="check the migrations one commit adds to another"
    )
    command.add_argument("--base", required=True, help="branch or commit to compare with")
    command.add_argument("--head", default="HEAD", help="branch or commit to check")
    command.set_defaults(run=_diff)

    command = commands.add_parser(
        "explain", parents=[project], help="list everything that uses a table or column"
    )
    command.add_argument("name", help="table, table.column, app.Model or app.Model.field")
    command.set_defaults(run=_explain)

    command = commands.add_parser("parse", help="print the schema changes in one migration as JSON")
    command.add_argument("migration", type=Path, help="a .sql file or a Django migration")
    command.add_argument("--app-label", help="Django app label, if it differs from the directory")
    command.set_defaults(run=_parse)
    return parser


def _init(options: argparse.Namespace) -> int:
    path = _directory(options.project) / FILE_NAME
    try:
        with path.open("x", encoding="utf-8", newline="\n") as file:
            file.write(TEMPLATE)
    except FileExistsError:
        raise UsageError(f"{path} already exists") from None
    except OSError as error:
        raise UsageError(f"cannot write {path}: {error.strerror}") from error
    print(f"Wrote {path}")
    return 0


def _index(options: argparse.Namespace) -> int:
    files, _ = _working_tree(options.project)
    registry, scan = _full_scan(files, options)
    code = sum(is_application_code(path) for path in files)
    tables = registry.snapshot().database.tables
    print(f"{len(registry.versions)} migrations, {len(tables)} tables, {code} source files")
    total = len(scan.references) + len(scan.unresolved)
    share = f" ({len(scan.unresolved) / total:.1%})" if total else ""
    print(f"{len(scan.references)} references, {len(scan.unresolved)} not understood{share}")
    counts = Counter((r.kind.value, r.confidence.value) for r in scan.references)
    for (kind, confidence), count in sorted(counts.items()):
        print(f"  {kind:6} {confidence:7} {count:7}")
    for problem in registry.problems:
        print(f"warning: {problem.location.file}: {problem.reason}", file=sys.stderr)
    return 0


def _analyze(options: argparse.Namespace) -> int:
    files, config = _working_tree(options.project)
    migration: Path = options.migration
    if migration.suffix not in (".py", ".sql"):
        raise UsageError(f"unsupported file type: {migration}")
    root = options.project.resolve()
    path = migration if migration.is_absolute() else Path.cwd() / migration
    if not path.is_file() and not migration.is_absolute():
        path = root / migration
    try:
        source = path.read_bytes()
    except OSError as error:
        raise UsageError(f"cannot read {migration}: {error.strerror}") from error
    try:
        name = path.resolve().relative_to(root).as_posix()
    except ValueError:
        raise UsageError(f"{migration} is outside the project {root}") from None
    if is_installed(name):
        raise UsageError(f"{migration} belongs to an installed package, which is not analyzed")
    files[name] = source
    with _cache(options) as cache:
        report = check_migration(files, name, config, cache)
    return _report(report, files, config, options)


def _diff(options: argparse.Namespace) -> int:
    repo = _directory(options.project)
    config = load_config(repo)
    head = resolve(repo, options.head)
    # Work that landed on the base branch since then is not part of this change.
    base = merge_base(repo, resolve(repo, options.base), head)
    files = read_commit(repo, head)
    with _cache(options) as cache:
        report = compare(read_commit(repo, base), files, config, cache)
    return _report(report, files, config, options)


def _report(
    report: Report, files: Mapping[str, bytes], config: Config, options: argparse.Namespace
) -> int:
    if options.format == "json":
        text = to_json(report)
    elif options.format == "markdown":
        text = to_markdown(report, files)
    else:
        text = to_text(report, files)
    print(text, end="")
    if options.annotations:
        print(to_annotations(report), end="")
    if options.summary is not None:
        try:
            with options.summary.open("a", encoding="utf-8", newline="\n") as file:
                file.write(to_markdown(report, files))
        except OSError as error:
            raise UsageError(f"cannot write {options.summary}: {error.strerror}") from error
    if options.sarif is not None:
        try:
            options.sarif.write_text(to_sarif(report), encoding="utf-8", newline="\n")
        except OSError as error:
            raise UsageError(f"cannot write {options.sarif}: {error.strerror}") from error
    if options.fail_on is not None:
        config.fail_on = options.fail_on
    return 1 if report.fails(config) else 0


def _explain(options: argparse.Namespace) -> int:
    files, _ = _working_tree(options.project)
    _, scan = _full_scan(files, options)
    wanted = options.name.lower()
    found = []
    for reference in scan.references:
        names = {reference.table, f"{reference.table}.{reference.column}"}
        if reference.model is not None:
            names |= {reference.model, f"{reference.model}.{reference.field}"}
        if wanted in {name.lower() for name in names}:
            found.append(reference)
    if not found:
        print(f"No uses of {options.name} found.")
        return 0
    print(f"{len(found)} uses of {options.name}")
    for reference in found:
        place = reference.location
        inside = f" in {reference.symbol}" if reference.symbol else ""
        print(f"{place.file}:{place.line}{inside}")
        print(f"  {reference.access.value}, {reference.confidence.value}: {reference.resolution}")
    return 0


def _parse(options: argparse.Namespace) -> int:
    path: Path = options.migration
    if path.suffix not in (".sql", ".py"):
        raise UsageError(f"unsupported file type: {path}")
    try:
        source = path.read_bytes()
    except OSError as error:
        raise UsageError(f"cannot read {path}: {error.strerror}") from error
    if path.suffix == ".sql":
        result = parse_sql(source.decode("utf-8-sig", errors="replace"), path.as_posix())
    else:
        # Resolved so that a bare filename still yields the app directory.
        label = options.app_label or path.resolve().parent.parent.name
        result = parse_django(source, path.as_posix(), app_label=label)
    print(json.dumps(result.to_dict(), indent=2))
    return 0


def _directory(path: Path) -> Path:
    if not path.is_dir():
        raise UsageError(f"not a directory: {path}")
    return path


def _working_tree(project: Path) -> tuple[dict[str, bytes], Config]:
    root = _directory(project)
    return read_directory(root), load_config(root)


def _full_scan(
    files: Mapping[str, bytes], options: argparse.Namespace
) -> tuple[Registry, ProjectScan]:
    with _cache(options) as cache:
        registry = Registry(files, cache)
        return registry, scan_project(files, registry.snapshot().database, cache=cache)


@contextmanager
def _cache(options: argparse.Namespace) -> Iterator[ScanCache | None]:
    """Results of the last run on this project, updated afterwards."""
    if options.no_cache:
        yield None
        return
    project = str(options.project.resolve())
    name = hashlib.sha256(project.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    path = (options.cache or _user_cache()) / f"{name}.cache"
    cache = ScanCache.load(path)
    yield cache
    try:
        cache.save(path)
    except OSError as error:
        # The results are complete either way.
        print(f"migrascope: cannot save {path}: {error.strerror}", file=sys.stderr)


def _user_cache() -> Path:
    folder = os.environ.get("LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME")
    return (Path(folder) if folder else Path.home() / ".cache") / "migrascope"
