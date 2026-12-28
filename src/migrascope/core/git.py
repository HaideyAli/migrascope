"""Reading project files from a Git commit or a directory, without checking anything out."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_SOURCES = (".py", ".sql")
_SKIPPED = {"node_modules", "venv", "env", "site-packages", "__pycache__", "build", "dist"}


class GitError(Exception):
    pass


def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
    command = ["git", "-C", str(repo), *arguments]
    try:
        result = subprocess.run(command, input=data, capture_output=True, check=False)
    except OSError as error:
        raise GitError(f"cannot run git: {error.strerror}") from error
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(message or f"git {arguments[0]} failed")
    return result.stdout


def resolve(repo: Path, revision: str) -> str:
    # --end-of-options keeps a branch name that starts with a dash from being read as a flag.
    found = git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    return found.decode().strip()


def merge_base(repo: Path, first: str, second: str) -> str:
    return git(repo, "merge-base", first, second).decode().strip()


def read_commit(repo: Path, commit: str) -> dict[str, bytes]:
    """Every Python and SQL file at ``commit``.

    ``git archive`` would be simpler, but on Windows it refuses whole commits over one file
    name the platform does not allow.
    """
    blobs = []
    for entry in git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        details, _, name = entry.partition(b"\t")
        # Leaves out symbolic links (120000), whose content is only a path, and submodules.
        if name.endswith((b".py", b".sql")) and details.startswith(b"100"):
            blobs.append((name.decode("utf-8", errors="replace"), details.split()[2]))
    batch = git(repo, "cat-file", "--batch", data=b"".join(sha + b"\n" for _, sha in blobs))
    files = {}
    position = 0
    for path, _ in blobs:
        end = batch.index(b"\n", position)
        size = int(batch[position:end].split()[2])
        files[path] = batch[end + 1 : end + 1 + size]
        position = end + size + 2
    return files


def read_directory(root: Path) -> dict[str, bytes]:
    """Python and SQL files under ``root``. Inside a Git repository, ignored files are left out."""
    try:
        listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        names = [n.decode("utf-8", errors="replace") for n in listed.split(b"\0") if n]
    except GitError:
        names = []
        for folder, folders, found in os.walk(root):
            folders[:] = [f for f in folders if f not in _SKIPPED and not f.startswith(".")]
            names += [(Path(folder) / f).relative_to(root).as_posix() for f in found]
    files = {}
    for name in sorted(names):
        path = root / name
        # A tracked file may be deleted, and a link may lead outside the project.
        if name.endswith(_SOURCES) and path.is_file() and not path.is_symlink():
            files[name] = path.read_bytes()
    return files
