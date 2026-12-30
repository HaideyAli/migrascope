import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.speed.__main__ import compare_digests, run, stop_if_different
from benchmarks.speed.report import percentile, render


def test_percentile_is_a_value_that_was_measured():
    values = [float(n) for n in range(1, 21)]
    assert percentile(values, 0.95) == 19
    assert percentile([5.0], 0.95) == 5


def test_a_run_that_finds_something_else_stops_the_benchmark():
    same = [{"kind": k, "commit": "a", "digest": "1"} for k in ("full", "reused")]
    compare_digests(same, ["a"], ["a"])
    compare_digests(same[1:], ["a"], [])
    with pytest.raises(SystemExit, match="different things"):
        compare_digests([*same, {"kind": "reused", "commit": "a", "digest": "2"}], ["a"], [])
    start = [{"kind": k, "commit": "0", "digest": k} for k in ("first", "cold")]
    with pytest.raises(SystemExit, match="first version"):
        compare_digests([*same, *start], ["a"], ["a"])
    with pytest.raises(SystemExit, match="missing"):
        compare_digests(same[1:], ["a"], ["a"])


def test_runs_agree_on_a_real_repository(tmp_path: Path):
    def git(*arguments: str) -> str:
        command = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t.t"]
        done = subprocess.run([*command, *arguments], capture_output=True, text=True, check=True)
        return done.stdout.strip()

    git("init", "-q")
    (tmp_path / "models.py").write_text(
        "from django.db import models\nclass A(models.Model):\n    x = models.TextField()\n"
    )
    (tmp_path / "views.py").write_text("from models import A\nA.objects.filter(x=1)\n")
    git("add", ".")
    git("commit", "-qm", "one")
    commit, saved = git("rev-parse", "HEAD"), tmp_path / "cache"
    full = run("scan", tmp_path, commit)
    cold, reused = (run("scan", tmp_path, commit, saved) for _ in range(2))
    assert full["digest"] == cold["digest"] == reused["digest"]
    assert (cold["scanned"], reused["scanned"], reused["reused"]) == (2, 0, 2)
    assert full["seconds"] > 0 and full["peak_mb"] > 0


def test_the_table_reports_medians():
    scans = [
        {"kind": kind, "commit": "a", "seconds": seconds, "peak_mb": 9, "scanned": 1, "cache_mb": 2}
        for kind, times in {"full": (9.0, 10.0, 30.0), "reused": (1.0,), "cold": (12.0,)}.items()
        for seconds in times
    ]
    record = {
        "repo": "a/b", "to": "f" * 40, "commits": 1, "files": 5, "lines": 7,
        "analyzer": "e" * 40, "machine": "m", "scans": scans, "checks": [],
    }  # fmt: skip
    text = render([json.loads(json.dumps(record))])
    assert "| a/b | 10.0 s | 30.0 s | 1.0 s | 1.0 s | 90% | 1 of 5 | 9 / 9 MB |" in text
    assert "not run" in text
    assert sys.executable not in text


def test_a_scan_that_disagrees_stops_the_benchmark_at_once() -> None:
    before = [{"kind": "full", "commit": "a", "digest": "1"}, {"kind": "parallel-2", "commit": "a"}]
    stop_if_different(before, "reused", "a", {"digest": "1"})
    stop_if_different(before, "reused", "b", {"digest": "2"})
    with pytest.raises(SystemExit, match="full 1, reused 2"):
        stop_if_different(before, "reused", "a", {"digest": "2"})
