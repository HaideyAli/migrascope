"""One timed run in a process of its own, so that nothing carries over from the run before.

It prints a digest of everything it found, to show that a faster run found the same.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from migrascope.core.git import read_commit
from migrascope.scanners.scan import ProjectScan, ProjectScanner, is_application_code
from migrascope.schema.registry import Registry


def main() -> None:
    mode, git_dir, commit, *rest = sys.argv[1:]
    result: dict[str, Any] = {}
    if mode == "parallel":
        parallel(Path(git_dir), commit, int(rest[0]))
        print(json.dumps(result))
        return
    files = read_commit(Path(git_dir), commit)
    if mode == "first":
        # The version before this work has no cache to pass.
        scan = ProjectScanner(files, Registry(files).snapshot().database).scan()
        result |= timed_digest(scan)
    elif mode == "scan":
        result |= scan_commit(files, Path(rest[0]) if rest else None)
    elif mode == "check":
        result |= check(files, read_commit(Path(git_dir), rest[0]), rest[1:])
    result["peak_mb"] = peak_memory()
    if mode == "size":
        code = [source for path, source in files.items() if is_application_code(path)]
        result["files"], result["lines"] = len(code), sum(s.count(b"\n") for s in code)
    print(json.dumps(result))


def scan_commit(files: Mapping[str, bytes], saved: Path | None) -> dict[str, Any]:
    from migrascope.scanners.cache import ScanCache

    cache = ScanCache.load(saved) if saved is not None else None
    scan = ProjectScanner(files, Registry(files, cache).snapshot().database, cache=cache).scan()
    if cache is None or saved is None:
        return timed_digest(scan)
    cache.save(saved)
    size = saved.stat().st_size
    return timed_digest(scan) | {
        "scanned": cache.scanned,
        "reused": cache.reused,
        "cache_mb": size / 1e6,
    }


def parallel(git_dir: Path, commit: str, workers: int) -> None:
    """A full scan divided over processes, each of which has to read the whole project."""
    from concurrent.futures import ProcessPoolExecutor
    from functools import partial

    from benchmarks.scan_head import scan_part

    with ProcessPoolExecutor(workers) as pool:
        list(pool.map(partial(scan_part, git_dir, commit, parts=workers), range(workers)))


def check(head: Mapping[str, bytes], base: Mapping[str, bytes], rest: list[str]) -> dict[str, Any]:
    """What ``migrascope diff`` does for a pull request."""
    from migrascope.analysis.engine import compare
    from migrascope.config import Config
    from migrascope.reports.render import to_json
    from migrascope.scanners.cache import ScanCache

    cache = ScanCache.load(Path(rest[0])) if rest else None
    report = compare(base, head, Config(), cache)
    if cache is not None:
        cache.save(Path(rest[0]))
    found = hashlib.sha256(to_json(report).encode()).hexdigest()[:16]
    return {"digest": found, "files": report.files_scanned}


def timed_digest(scan: ProjectScan) -> dict[str, Any]:
    started = time.perf_counter()
    found = digest(scan)
    return {"digest": found, "untimed": time.perf_counter() - started}


def digest(scan: ProjectScan) -> str:
    found = hashlib.sha256()
    for part in (scan.references, scan.unresolved, scan.uses):
        for item in part:
            # The first version repeats SQLGlot's choice of one of several missing keywords.
            text = re.sub(
                r"Required keyword: '\w+' missing", "Required keyword missing", repr(item)
            )
            found.update(text.encode("utf-8", "surrogatepass"))
    return found.hexdigest()[:16]


def peak_memory() -> int:
    """The most memory this process has used, in megabytes."""
    if sys.platform != "win32":
        import resource

        unit = 1 if sys.platform == "darwin" else 1024
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit // 1_000_000

    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = (
            ("size", wintypes.DWORD),
            ("faults", wintypes.DWORD),
            ("peak", ctypes.c_size_t),
            *((f"other_{number}", ctypes.c_size_t) for number in range(7)),
        )

    counters = Counters(size=ctypes.sizeof(Counters))
    process = ctypes.windll.kernel32.GetCurrentProcess
    process.restype = wintypes.HANDLE
    ctypes.windll.psapi.GetProcessMemoryInfo(
        wintypes.HANDLE(process()), ctypes.byref(counters), counters.size
    )
    return int(counters.peak // 1_000_000)


if __name__ == "__main__":
    main()
