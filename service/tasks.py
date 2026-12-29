"""The work itself, in Celery workers, because a scan can outlast a web request."""

from __future__ import annotations

import json
import logging
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

from celery import Celery, Task
from celery.signals import setup_logging, worker_process_init
from redis import Redis

from migrascope.analysis.engine import compare
from migrascope.config import Config
from migrascope.core.git import GitError, merge_base, read_commit
from migrascope.reports.render import to_json
from migrascope.scanners.cache import ScanCache
from migrascope.scanners.scan import scan_project
from migrascope.schema.registry import Registry
from service.clones import FetchError, fetch
from service.logs import set_up_logs
from service.settings import read_settings
from service.store import Row, Store

log = logging.getLogger("service.tasks")
settings = read_settings()
store = Store(settings.database_url)
redis = Redis.from_url(settings.redis_url)
# A scan that takes its worker down with it would otherwise be handed to the next one forever.
_MAX_ATTEMPTS = 6
# A week without use, after which a full scan is no great loss.
_KEEP_SECONDS = 7 * 24 * 3600

app = Celery("migrascope", broker=settings.redis_url)
app.conf.update(
    # Only for a job that does not react to its own time limit, below.
    task_time_limit=settings.scan_seconds + 30,
    # A worker that dies in the middle of a scan leaves the job to another one.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_max_memory_per_child=settings.worker_memory,
    broker_transport_options={"visibility_timeout": 4 * settings.scan_seconds},
    broker_connection_retry_on_startup=True,
    task_ignore_result=True,
)


class OutOfTime(BaseException):
    """Not an Exception, because the analyzer survives any error in a single file."""


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    if sys.platform == "win32":
        # There is no such timer. The service itself always runs on Linux.
        yield
        return

    def stop(*_: object) -> None:
        raise OutOfTime

    previous = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@setup_logging.connect
def _logs(**_: Any) -> None:
    set_up_logs()


@worker_process_init.connect
def _open_pool(**_: Any) -> None:
    # Database connections do not survive the fork that creates a worker process.
    store.pool.open()


def load_cache(repo: str) -> ScanCache:
    saved = redis.get(f"cache:{repo}")
    return ScanCache.from_bytes(saved) if isinstance(saved, bytes) else ScanCache()


def save_cache(repo: str, cache: ScanCache) -> None:
    redis.set(f"cache:{repo}", cache.to_bytes(), ex=_KEEP_SECONDS)


@app.task(bind=True, max_retries=3)
def run_scan(task: Task[Any, Any], scan_id: str) -> None:
    key = UUID(scan_id)
    scan = store.start(key)
    if scan is None:
        return
    if scan["attempts"] > _MAX_ATTEMPTS:
        store.fail(key, "the worker stopped every time it tried this scan")
        return
    started = time.perf_counter()
    try:
        with time_limit(settings.scan_seconds):
            data = check(key, scan)
    except FetchError as error:
        if task.request.retries >= (task.max_retries or 0):
            store.fail(key, f"cannot fetch the repository: {error}")
            return
        raise task.retry(exc=error, countdown=5 * 2**task.request.retries) from error
    except OutOfTime:
        store.fail(key, f"stopped after {settings.scan_seconds} seconds")
        log.warning("timed out", extra={"data": {"scan": scan_id, "repo": scan["repo"]}})
    except GitError as error:
        store.fail(key, f"cannot read the repository: {error}")
    except Exception as error:
        store.fail(key, f"internal error: {type(error).__name__}")
        log.exception("failed", extra={"data": {"scan": scan_id, "repo": scan["repo"]}})
    else:
        seconds = round(time.perf_counter() - started, 3)
        log.info("done", extra={"data": {**data, "seconds": seconds}})


def check(key: UUID, scan: Row) -> Row:
    started = time.perf_counter()
    repo, head = scan["repo"], scan["head"]
    clone = up_to_date_clone(repo, [scan["base"], head])
    base = merge_base(clone, scan["base"], head)
    fetched = time.perf_counter()
    cache = load_cache(repo)
    found = compare(read_commit(clone, base), read_commit(clone, head), Config(), cache)
    report = json.loads(to_json(found))
    store.finish(key, report, scanned=cache.scanned, reused=cache.reused)
    # After the report is there to read, because it only helps the next scan.
    save_cache(repo, cache)
    return {
        "scan": key,
        "repo": repo,
        "verdict": report["verdict"],
        "fetch_seconds": round(fetched - started, 3),
        "files_scanned": cache.scanned,
        "files_reused": cache.reused,
    }


def up_to_date_clone(repo: str, commits: list[str]) -> Path:
    # Two jobs must not change the same clone at once.
    with redis.lock(f"clone:{repo}", timeout=settings.scan_seconds):
        return fetch(repo, commits, clones=settings.clones, git_url=settings.git_url)


@app.task(max_retries=0)
def index(repo: str, commit: str) -> None:
    """Scan a whole commit, so that the next pull request finds its results ready."""
    started = time.perf_counter()
    clone = up_to_date_clone(repo, [commit])
    files, cache = read_commit(clone, commit), load_cache(repo)
    scan_project(files, Registry(files, cache).snapshot().database, cache=cache)
    save_cache(repo, cache)
    seconds = round(time.perf_counter() - started, 3)
    data = {"repo": repo, "commit": commit, "seconds": seconds, "files_scanned": cache.scanned}
    log.info("indexed", extra={"data": data})
