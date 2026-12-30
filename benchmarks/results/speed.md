# Speed

Written by `python -m benchmarks.speed`. Every run is a separate process, and the time covers all of it: starting Python, reading the commit from Git, replaying the migrations, scanning, and loading and saving the cache. Variants take turns.

## Whole-project scan

Consecutive commits are replayed. **Reused** starts from the results the commit before left behind. **Full** starts from nothing. Both found exactly the same on every commit that was scanned in full. Every reused scan was repeated, and every full scan is of another commit. The numbers of runs are under Setup.

| Project | Full: median | p95 | Reused: median | p95 | Lower median | Files scanned again (median) | Peak memory, full / reused |
|---|---|---|---|---|---|---|---|
| zulip/zulip | 22.5 s | 31.4 s | 2.4 s | 6.2 s | 89% | 0 of 1,103 | 708 / 366 MB |
| saleor/saleor | 34.1 s | 38.6 s | 4.5 s | 32.6 s | 87% | 22 of 2,898 | 1039 / 1113 MB |

## Before and after, and what the cache costs

**First version** is the analyzer before this work, which found the same. **Building the cache** is a full scan that also saves its results. **Two and four processes** divide a full scan. That is not part of the analyzer: every process needs a project of its own in memory, and only a scan that starts from nothing gets faster.

| Project | First version | Full scan now | Building the cache | Cache size | Two processes | Four processes |
|---|---|---|---|---|---|---|
| zulip/zulip | 28.9 s | 22.5 s | 26.9 s | 15 MB | 24.9 s | 21.6 s |
| saleor/saleor | 49.2 s | 34.1 s | 39.5 s | 23 MB | 30.3 s | 27.4 s |

## Checking a migration

`migrascope diff` on commits that add a destructive migration. It only scans files that mention a changed name, so it is faster than a whole scan to begin with. **Reused** starts from a scan of the parent commit.

| Project | Commits | Full: median | p95 | Reused: median | p95 | Lower median |
|---|---|---|---|---|---|---|
| zulip/zulip | 10 | 11.8 s | 26.6 s | 10.6 s | 21.6 s | 11% |
| saleor/saleor | 10 | 2.8 s | 64.1 s | 2.3 s | 55.5 s | 17% |

## Setup

- zulip/zulip: 20 commits up to `c34b9078a0`, 1,103 files and 401,613 lines without migrations. 200 reused and 20 full scans. Analyzer `4b9f94d8c8`.
- saleor/saleor: 20 commits up to `30e96205b5`, 2,898 files and 800,866 lines without migrations. 200 reused and 20 full scans. Analyzer `4b9f94d8c8`.
- Intel(R) Core(TM) Ultra 5 125U, Windows 11, Python 3.12.16
