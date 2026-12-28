# Benchmark methodology

These rules were written before any case was mined or scored. A change to them after the dataset is frozen is recorded at the end of this file with its reason.

## What one case is

A case is one destructive schema change from a project's real history, replayed at the **parent** of the commit that introduced the migration. The analyzer sees the code as it was just before the change, plus the migration.

A schema change is destructive if it is a Django `RenameField`, `RemoveField`, `RenameModel` or `DeleteModel`. Raw SQL has no model name to anchor labels to, so migrations whose only destructive change is in `RunSQL` are counted and excluded.

`SeparateDatabaseAndState` can change Django's model state and the database separately. Each case records its scope: `state`, `database` or `both`. If one commit makes the same change in both halves, that is one case with scope `both`.

Cases from the same commit are not independent. Dataset size is therefore stated in **commits** as well as cases, and confidence intervals resample by commit.

## What counts as an affected reference

A code location that uses the changed table or column and would fail or give wrong results once the migration has run. This includes locations the original developers missed.

- Locations are matched by file and line.
- Test files are labeled and reported separately from application code.
- Migration files never count.
- For a `state` change, "fails" means Django code using the old model or field name. For a `database` change, it means SQL reaching the old table or column.

A person assigns every label. Labelers do not see the analyzer's output for a case before labeling it.

## Repositories and split

| Repository | Role |
|---|---|
| zulip/zulip | Development |
| saleor/saleor | Development |
| netbox-community/netbox | Held out |
| wagtail/wagtail | Held out |
| pretix/pretix | Held out |

The split is by repository, so held-out results measure behavior on unseen projects. Held-out cases are not inspected while the analyzer is developed, and mining prints only counts for them. History is read up to a commit pinned in `benchmarks/mining/repos.toml`.

## Which commits are considered

Every non-merge commit reachable from the pinned commit that adds a Python file under a `migrations/` directory.

Git reports a new migration as a rename when the commit also deletes a similar one. Renamed files are therefore read too, and only the operations the old file did not contain are considered. Moving or renumbering a migration adds no case.

Two kinds of change are not visible to this method: edits to a migration that already existed, and changes made only while resolving a merge.

History is used instead of the current files because projects delete old migrations when they squash them.

## Groups

Code files are changed `.py` files that are neither tests nor migrations.

| Group | Code files changed in the commit | Use |
|---|---|---|
| `main` | 1 to 15 | Headline precision and recall, and the minimum dataset size |
| `zero_code` | 0 | Reported separately: often safe migrations, which test for false alarms |

More than 15 is excluded because labeling by hand becomes unreliable. This makes the benchmark unrepresentative of very large refactors.

A test file is one inside a `test`, `tests` or `testing` directory, or named `tests.py`, `conftest.py`, `test_*.py` or `*_test.py`.

## Exclusions

Every excluded candidate is recorded with the first matching reason.

| Reason | Rule |
|---|---|
| `squashed_migration` | The file has a non-empty `replaces`. It repeats changes already counted. |
| `test_app_migration` | The migration is inside a `test`, `tests` or `testing` directory. |
| `no_parent_commit` | There is no earlier version of the code to analyze. |
| `south_migration` | The file uses South, the tool that preceded Django 1.7 migrations. Counted per file, whether or not it is destructive. |
| `raw_sql_only` | The only destructive changes are in raw SQL. |
| `unresolved_operation` | A destructive operation has computed arguments, so the target is unknown. |
| `opaque_operation` | A custom operation class, code that builds the operations list, or a file that does not parse. It may or may not be destructive. Counted per occurrence. |
| `added_in_same_commit` | The model or field is also created in the same commit, or another field is renamed to its name. It either did not exist at the parent commit or still exists afterwards. |
| `duplicate_change` | An earlier commit made the same change with the same scope, for example before a revert. |
| `too_many_code_files` | The commit changes more than 15 code files. |

`RunPython`, and raw SQL that cannot be read, are not recorded as candidates. Neither uses the four operations above.

If a commit renames a model and also changes one of its fields, the field's case records the model's earlier name as `parent_model`, because that is the name in the code being analyzed.

## Choosing which cases to label

If not every case is labeled, the order is fixed in advance. Commits are sorted by the SHA-256 of `migrascope-v1:<repo>:<commit>`, and one case per commit is taken, in the same hash order, before any commit is used twice. Held-out labeling takes the three repositories in turn.

## Known limits

- Five open-source Django projects do not represent all Django code.
- Dataset files hold commit IDs, paths and names. They contain no third-party source code.

## Changes to these rules

**Version 2, before any case was labeled or scored.** A code review of version 1 found that the miner did not follow the rules above. The dataset was rebuilt once.

- Migrations that Git reported as renames were skipped, which lost new destructive changes without recording them.
- Changing a field on a model renamed in the same commit was excluded as if the model were new.
- A migration whose own file name looked like a test was excluded as a test application.
- Custom and computed operations left no exclusion record. They are now `opaque_operation`.
- A field or model rename that keeps its column or table is now recorded with scope `state`.
