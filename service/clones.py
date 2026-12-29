"""Bare clones of the repositories the service checks. No file is ever checked out."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

# Also covers a server that stops sending in the middle of a transfer.
_FETCH_SECONDS = 240


class FetchError(Exception):
    """The repository could not be fetched. Trying again later may work."""


def fetch(repo: str, commits: list[str], *, clones: Path, git_url: str) -> Path:
    """A local clone that has every one of ``commits``."""
    clone = clones / f"{repo}.git"
    if not (clone / "HEAD").exists():
        clone.parent.mkdir(parents=True, exist_ok=True)
        unfinished = clone.with_suffix(".partial")
        shutil.rmtree(unfinished, ignore_errors=True)
        _git("clone", "--quiet", "--bare", f"{git_url}/{repo}.git", str(unfinished))
        unfinished.rename(clone)
    missing = [commit for commit in commits if not _has(clone, commit)]
    if missing:
        # By id, because the head of a pull request from a fork is on no branch here.
        _git("-C", str(clone), "fetch", "--quiet", "--no-tags", "origin", *missing)
    return clone


def _has(clone: Path, commit: str) -> bool:
    command = ["git", "-C", str(clone), "cat-file", "-e", f"{commit}^{{commit}}"]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def _git(*arguments: str) -> None:
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        subprocess.run(
            ["git", *arguments],
            env=environment,
            capture_output=True,
            check=True,
            timeout=_FETCH_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise FetchError("git took too long") from error
    except subprocess.CalledProcessError as error:
        message = error.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise FetchError(message or "git failed") from error
