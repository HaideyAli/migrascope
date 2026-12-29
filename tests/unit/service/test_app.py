import hashlib
import hmac
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from service import app as module
from service.app import create_app
from service.settings import Settings, read_settings

SETTINGS = Settings(
    database_url="", redis_url="", api_key="key", webhook_secret="secret",
    allowed_repos=frozenset({"acme/shop"}), clones=Path("clones"),
)  # fmt: skip
KEY = {"Authorization": "Bearer key"}
BASE, HEAD = "a" * 40, "b" * 40
SCAN = {"repo": "acme/shop", "base": BASE, "head": HEAD}


class Pool:
    def open(self) -> None: ...
    def close(self) -> None: ...

    @contextmanager
    def connection(self):
        yield None


class MemoryStore:
    def __init__(self) -> None:
        self.pool = Pool()
        self.scans: dict[UUID, dict] = {}
        self.deliveries: set[str] = set()
        self.up = True

    def is_up(self) -> bool:
        if not self.up:
            raise RuntimeError
        return True

    def add_scan(self, repo: str, base: str, head: str):
        for scan in self.scans.values():
            if (scan["repo"], scan["base"], scan["head"]) == (repo, base, head):
                return scan, False
        scan = {
            "id": uuid4(), "repo": repo, "base": base, "head": head, "status": "queued",
            "verdict": None, "error": None, "created_at": datetime.now(UTC), "started_at": None,
            "finished_at": None, "files_scanned": None, "files_reused": None, "report": None,
        }  # fmt: skip
        self.scans[scan["id"]] = scan
        return scan, True

    def scan(self, scan_id: UUID):
        return self.scans.get(scan_id)

    def fail(self, scan_id: UUID, error: str) -> None:
        self.scans[scan_id] |= {"status": "failed", "error": error}

    def is_new_delivery(self, delivery: str) -> bool:
        is_new = delivery not in self.deliveries
        self.deliveries.add(delivery)
        return is_new

    def forget_delivery(self, delivery: str) -> None:
        self.deliveries.discard(delivery)


class Jobs:
    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.up = True

    def scan(self, scan_id: UUID) -> None:
        if not self.up:
            raise ConnectionError
        self.sent.append(("scan", scan_id))

    def index(self, repo: str, commit: str) -> None:
        self.sent.append(("index", repo, commit))


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def jobs() -> Jobs:
    return Jobs()


@pytest.fixture
def client(store: MemoryStore, jobs: Jobs, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(module, "migrate", lambda connection: [])
    monkeypatch.setattr(module, "set_up_logs", lambda: None)
    with TestClient(create_app(SETTINGS, store, jobs), raise_server_exceptions=False) as client:
        yield client


def pull_request(action: str = "opened", repo: str = "acme/shop") -> dict:
    pull = {"base": {"sha": BASE}, "head": {"sha": HEAD}}
    return {"action": action, "repository": {"full_name": repo}, "pull_request": pull}


def deliver(client: TestClient, event: dict, kind: str = "pull_request", **headers: str):
    body = json.dumps(event).encode()
    signature = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    sent = {
        "X-GitHub-Event": kind,
        "X-GitHub-Delivery": "1",
        "X-Hub-Signature-256": f"sha256={signature}",
        **headers,
    }
    return client.post("/webhooks/github", content=body, headers=sent)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": ""}])
def test_every_scan_endpoint_needs_the_key(client: TestClient, headers: dict[str, str]):
    address = f"/scans/{uuid4()}"
    assert client.post("/scans", json=SCAN, headers=headers).status_code == 401
    assert client.get(address, headers=headers).status_code == 401
    assert client.get(f"{address}/report", headers=headers).status_code == 401
    assert client.get("/health").status_code == 200


def test_a_scan_is_queued_once(client: TestClient, jobs: Jobs):
    first = client.post("/scans", json=SCAN, headers=KEY)
    second = client.post("/scans", json=SCAN, headers=KEY)
    assert (first.status_code, first.json()["status"]) == (202, "queued")
    assert first.json()["id"] == second.json()["id"]
    assert len(jobs.sent) == 1


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"repo": "someone/else"}, 403),
        ({"head": "main"}, 422),
        ({"head": "--upload-pack=touch /tmp/x"}, 422),
        ({"base": BASE + "\n"}, 422),
    ],
)
def test_only_allowed_repositories_and_full_commit_ids(
    client: TestClient, jobs: Jobs, change: dict[str, str], code: int
):
    assert client.post("/scans", json=SCAN | change, headers=KEY).status_code == code
    assert not jobs.sent


def test_a_report_is_available_once_the_scan_is_done(client: TestClient, store: MemoryStore):
    scan_id = client.post("/scans", json=SCAN, headers=KEY).json()["id"]
    assert client.get(f"/scans/{scan_id}/report", headers=KEY).status_code == 409
    store.scans[UUID(scan_id)] |= {"status": "done", "report": {"verdict": "ok"}}
    assert client.get(f"/scans/{scan_id}/report", headers=KEY).json() == {"verdict": "ok"}
    assert client.get(f"/scans/{uuid4()}", headers=KEY).status_code == 404


def test_a_scan_does_not_look_queued_when_the_queue_is_down(
    client: TestClient, store: MemoryStore, jobs: Jobs
):
    jobs.up = False
    assert client.post("/scans", json=SCAN, headers=KEY).status_code == 503
    assert [scan["status"] for scan in store.scans.values()] == ["failed"]


def test_a_webhook_needs_the_right_signature(client: TestClient, jobs: Jobs):
    for signature in ("", "sha256=", "sha256=" + "0" * 64, "sha1=x"):
        sent = deliver(client, pull_request(), **{"X-Hub-Signature-256": signature})
        assert sent.status_code == 401
    assert not jobs.sent


def test_a_repeated_webhook_does_nothing(client: TestClient, jobs: Jobs):
    assert deliver(client, pull_request()).json()["status"] == "queued"
    assert deliver(client, pull_request()).json() == {"status": "already received"}
    assert len(jobs.sent) == 1


def test_a_webhook_that_failed_can_be_delivered_again(client: TestClient, jobs: Jobs):
    jobs.up = False
    assert deliver(client, pull_request()).status_code == 503
    jobs.up = True
    assert deliver(client, pull_request()).status_code == 202


def test_only_events_that_change_the_code_start_a_scan(client: TestClient, jobs: Jobs):
    assert deliver(client, pull_request("labeled")).json() == {"status": "ignored"}
    assert deliver(client, {}, "issues").json() == {"status": "ignored"}
    assert (
        deliver(client, pull_request(repo="someone/else"), **{"X-GitHub-Delivery": "2"}).status_code
        == 403
    )
    assert not jobs.sent


def test_a_push_to_the_default_branch_prepares_the_cache(client: TestClient, jobs: Jobs):
    repo = {"full_name": "acme/shop", "default_branch": "main"}
    push = {"repository": repo, "ref": "refs/heads/main", "after": HEAD, "deleted": False}
    assert deliver(client, push, "push").json() == {"status": "indexing"}
    other = push | {"ref": "refs/heads/topic"}
    ignored = deliver(client, other, "push", **{"X-GitHub-Delivery": "2"})
    assert ignored.json() == {"status": "ignored"}
    assert jobs.sent == [("index", "acme/shop", HEAD)]


def test_a_huge_body_is_refused(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(module, "_MAX_BODY", 10)
    assert deliver(client, pull_request()).status_code == 413


def test_health_reports_a_lost_database(client: TestClient, store: MemoryStore):
    store.up = False
    assert client.get("/health").status_code == 503


def test_settings_refuse_to_start_half_configured():
    complete = {
        "DATABASE_URL": "x", "REDIS_URL": "x", "API_KEY": "x", "WEBHOOK_SECRET": "x",
        "ALLOWED_REPOS": "acme/shop, acme/api",
    }  # fmt: skip
    assert read_settings(complete).allowed_repos == {"acme/shop", "acme/api"}
    for name in complete:
        with pytest.raises(RuntimeError, match=name):
            read_settings(complete | {name: ""})
    for repo in ("../../etc", "-x/y", "acme"):
        with pytest.raises(RuntimeError, match="ALLOWED_REPOS"):
            read_settings(complete | {"ALLOWED_REPOS": repo})
