"""The HTTP side: accepts work, and reports what became of it."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, StringConstraints

from service.logs import set_up_logs
from service.settings import Settings, read_settings
from service.store import Row, Store, migrate

log = logging.getLogger("service.app")
# GitHub sends at most 25 MB. Nothing this service reads is anywhere near that.
_MAX_BODY = 5_000_000
_CHECKED = {"opened", "reopened", "synchronize", "ready_for_review"}

type Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


class ScanRequest(BaseModel):
    repo: str
    base: Commit
    head: Commit


class Queue:
    """What the web process needs from Celery."""

    def scan(self, scan_id: UUID) -> None:
        from service.tasks import run_scan

        run_scan.delay(str(scan_id))

    def index(self, repo: str, commit: str) -> None:
        from service.tasks import index

        index.delay(repo, commit)


def create_app(
    settings: Settings | None = None, store: Store | None = None, queue: Queue | None = None
) -> FastAPI:
    config = settings or read_settings()
    scans = store or Store(config.database_url)
    jobs = queue or Queue()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        set_up_logs()
        scans.pool.open()
        with scans.pool.connection() as connection:
            log.info("migrated", extra={"data": {"applied": migrate(connection)}})
        yield
        scans.pool.close()

    app = FastAPI(title="Migrascope", lifespan=lifespan, openapi_url=None)

    def needs_key(authorization: Annotated[str, Header()] = "") -> None:
        given = authorization.removeprefix("Bearer ").encode()
        if not hmac.compare_digest(given, config.api_key.encode()):
            raise HTTPException(401, "missing or wrong API key")

    def start(repo: str, base: str, head: str) -> Row:
        if repo not in config.allowed_repos:
            raise HTTPException(403, "this repository is not on the allowlist")
        scan, is_new = scans.add_scan(repo, base, head)
        if is_new:
            try:
                jobs.scan(scan["id"])
            except Exception as error:
                # Otherwise it would look queued forever. A failed scan can be asked for again.
                scans.fail(scan["id"], "the job queue is unavailable")
                raise HTTPException(503, "the job queue is unavailable") from error
            log.info("queued", extra={"data": {"scan": scan["id"], "repo": repo, "head": head}})
        return scan

    def find(scan_id: UUID) -> Row:
        scan = scans.scan(scan_id)
        if scan is None:
            raise HTTPException(404, "no such scan")
        return scan

    @app.get("/health")
    def health(response: Response) -> dict[str, str]:
        try:
            scans.is_up()
        except Exception:
            response.status_code = 503
            return {"status": "database unavailable"}
        return {"status": "ok"}

    @app.post("/scans", status_code=202, dependencies=[Depends(needs_key)])
    def submit(wanted: ScanRequest) -> dict[str, Any]:
        return _status(start(wanted.repo, wanted.base, wanted.head))

    @app.get("/scans/{scan_id}", dependencies=[Depends(needs_key)])
    def status(scan_id: UUID) -> dict[str, Any]:
        return _status(find(scan_id))

    @app.get("/scans/{scan_id}/report", dependencies=[Depends(needs_key)])
    def report(scan_id: UUID) -> Any:
        scan = find(scan_id)
        if scan["status"] != "done":
            raise HTTPException(409, f"the scan is {scan['status']}")
        return scan["report"]

    @app.post("/webhooks/github", status_code=202)
    async def webhook(
        request: Request,
        x_github_event: Annotated[str, Header()] = "",
        x_github_delivery: Annotated[str, Header()] = "",
        x_hub_signature_256: Annotated[str, Header()] = "",
    ) -> dict[str, Any]:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > _MAX_BODY:
                raise HTTPException(413, "too large")
        expected = hmac.new(config.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(x_hub_signature_256.encode(), f"sha256={expected}".encode()):
            raise HTTPException(401, "wrong signature")
        handler = {"pull_request": _pull_request, "push": _push}.get(x_github_event)
        if handler is None or not x_github_delivery:
            return {"status": "ignored"}
        event = json.loads(body)
        return await run_in_threadpool(handle, handler, event, x_github_delivery)

    def handle(handler: Handler, event: Any, delivery: str) -> dict[str, Any]:
        if not scans.is_new_delivery(delivery):
            return {"status": "already received"}
        try:
            return handler(event, start, jobs, config)
        except Exception:
            # It can be delivered again, and must not be mistaken for one that was handled.
            scans.forget_delivery(delivery)
            raise

    return app


type Handler = Callable[[Any, Callable[[str, str, str], Row], Queue, Settings], dict[str, Any]]


def _pull_request(
    event: Any, start: Callable[[str, str, str], Row], _: Queue, __: Settings
) -> dict[str, Any]:
    if event["action"] not in _CHECKED:
        return {"status": "ignored"}
    pull = event["pull_request"]
    return _status(
        start(event["repository"]["full_name"], pull["base"]["sha"], pull["head"]["sha"])
    )


def _push(
    event: Any, _: Callable[[str, str, str], Row], jobs: Queue, config: Settings
) -> dict[str, Any]:
    """Pull requests are compared with the default branch, so its results are worth having."""
    repo = event["repository"]
    if event["ref"] != f"refs/heads/{repo['default_branch']}" or event["deleted"]:
        return {"status": "ignored"}
    if repo["full_name"] not in config.allowed_repos:
        raise HTTPException(403, "this repository is not on the allowlist")
    jobs.index(repo["full_name"], event["after"])
    return {"status": "indexing"}


def _status(scan: Row) -> dict[str, Any]:
    shown = (
        "id", "repo", "base", "head", "status", "verdict", "error", "created_at", "started_at",
        "finished_at", "files_scanned", "files_reused",
    )  # fmt: skip
    return {name: scan[name] for name in shown}
