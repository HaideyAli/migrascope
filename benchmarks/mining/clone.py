"""Bare clones of the benchmark repositories.

Bare clones never check files out, so nothing from a third-party project can be executed
or picked up by local tooling.
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

REPOS_FILE = Path(__file__).with_name("repos.toml")


@dataclass(frozen=True, slots=True)
class Repo:
    name: str
    role: str
    pin: str

    @property
    def short_name(self) -> str:
        return self.name.split("/")[1]

    def git_dir(self, root: Path) -> Path:
        return root / self.role / f"{self.short_name}.git"


def load_repos(path: Path = REPOS_FILE) -> list[Repo]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return [Repo(**entry) for entry in data["repo"]]


def ensure_clone(repo: Repo, root: Path) -> Path:
    git_dir = repo.git_dir(root)
    if not git_dir.exists():
        git_dir.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/{repo.name}.git"
        partial = git_dir.with_suffix(".partial")
        if partial.exists():
            # Left behind by an interrupted run.
            shutil.rmtree(partial, onexc=_remove_read_only)
        subprocess.run(
            ["git", "clone", "--quiet", "--bare", "--single-branch", url, str(partial)],
            check=True,
        )
        partial.rename(git_dir)
    if not _has_commit(git_dir, repo.pin):
        raise RuntimeError(f"{repo.name}: pinned commit is not in {git_dir}")
    return git_dir


def _remove_read_only(retry: Callable[[str], object], path: str, _: BaseException) -> None:
    # Git marks pack files read-only, which Windows refuses to delete.
    Path(path).chmod(0o700)
    retry(path)


def _has_commit(git_dir: Path, commit: str) -> bool:
    command = ["git", "--git-dir", str(git_dir), "cat-file", "-e", f"{commit}^{{commit}}"]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0
