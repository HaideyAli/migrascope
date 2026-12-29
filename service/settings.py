"""Configuration from the environment. The service does not start with a missing secret."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    redis_url: str
    api_key: str
    webhook_secret: str
    # Only these are ever cloned.
    allowed_repos: frozenset[str]
    # Where the bare clones are kept.
    clones: Path
    git_url: str = "https://github.com"
    scan_seconds: int = 300
    # Memory after which a worker process is replaced, in kilobytes.
    worker_memory: int = 1_500_000


def read_settings(environment: Mapping[str, str] = os.environ) -> Settings:
    def required(name: str) -> str:
        value = environment.get(name, "")
        if not value:
            raise RuntimeError(f"{name} is not set")
        return value

    repos = frozenset(filter(None, re.split(r"[\s,]+", required("ALLOWED_REPOS"))))
    if wrong := [repo for repo in repos if not REPO_NAME.fullmatch(repo)]:
        raise RuntimeError(f"ALLOWED_REPOS: not an owner/name pair: {sorted(wrong)[0]}")
    return Settings(
        database_url=required("DATABASE_URL"),
        redis_url=required("REDIS_URL"),
        api_key=required("API_KEY"),
        webhook_secret=required("WEBHOOK_SECRET"),
        allowed_repos=repos,
        clones=Path(environment.get("CLONES", "/var/lib/migrascope")),
        git_url=environment.get("GIT_URL", "https://github.com").rstrip("/"),
        scan_seconds=int(environment.get("SCAN_SECONDS", "300")),
        worker_memory=int(environment.get("WORKER_MEMORY_KB", "1500000")),
    )
