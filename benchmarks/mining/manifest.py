"""Writing the dataset and the manifest that freezes it."""

from __future__ import annotations

import hashlib
import json
from importlib.metadata import version
from pathlib import Path
from typing import Any

from benchmarks.mining.mine import MinedRepo

# Bump when a rule in METHODOLOGY.md changes.
RULES_VERSION = 1


def build(mined: list[MinedRepo]) -> dict[str, bytes]:
    """Every dataset file by relative path, including manifest.json."""
    files: dict[str, bytes] = {}
    repos = []
    for result in mined:
        repo = result.repo
        hashes = {}
        for suffix, records in (("cases", result.cases), ("excluded", result.excluded)):
            path = f"{repo.role}/{repo.short_name}.{suffix}.jsonl"
            files[path] = b"".join(_dump(record) + b"\n" for record in records)
            hashes[path] = hashlib.sha256(files[path]).hexdigest()
        repos.append(
            {
                "name": repo.name,
                "role": repo.role,
                "pin": repo.pin,
                "counts": result.counts(),
                "sha256": hashes,
            }
        )
    manifest = {
        "rules_version": RULES_VERSION,
        "parsers": {p: version(p) for p in ("sqlglot", "tree-sitter", "tree-sitter-python")},
        "repos": repos,
    }
    files["manifest.json"] = json.dumps(manifest, indent=2).encode() + b"\n"
    return files


def digest(files: dict[str, bytes]) -> str:
    return hashlib.sha256(files["manifest.json"]).hexdigest()


def differing(files: dict[str, bytes], output: Path) -> list[str]:
    return [
        path
        for path, content in files.items()
        if not (output / path).is_file() or (output / path).read_bytes() != content
    ]


def write(files: dict[str, bytes], output: Path) -> None:
    for path, content in files.items():
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _dump(record: dict[str, Any]) -> bytes:
    return json.dumps(record, ensure_ascii=False).encode()
