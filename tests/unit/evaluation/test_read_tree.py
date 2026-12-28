import subprocess
from pathlib import Path

from benchmarks.cases import read_tree


def test_reads_code_at_a_commit(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        command = ["git", "-C", str(tmp_path), "-c", "core.autocrlf=false", *identity, *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    (tmp_path / "a.py").write_bytes(b"x = 1\n")
    (tmp_path / "empty.py").write_bytes(b"")
    (tmp_path / "q.sql").write_bytes(b"SELECT 1")
    (tmp_path / "page.html").write_bytes(b"<p>")
    git("add", "-A")
    git("commit", "-qm", "x")
    commit = git("rev-parse", "HEAD")
    (tmp_path / "a.py").write_bytes(b"changed")
    files = read_tree(tmp_path / ".git", commit)
    assert files == {"a.py": b"x = 1\n", "empty.py": b"", "q.sql": b"SELECT 1"}
