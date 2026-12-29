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

- The definition of a field or model counts, on its first line, when the database loses the column or table. Django names every field of a model in its queries, so the definition alone makes them fail.

Most labels are AI-made. See "Who assigned the labels". Labels are assigned without looking at the analyzer's output for the case.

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

More than 15 is excluded because labeling becomes unreliable. This makes the benchmark unrepresentative of very large refactors.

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

## Which lines are labeled

These rules, and the scoring rules below, were written before any case was labeled.

The labeler judges **candidate lines**: every line of the code at the parent commit that

- contains the old name as a whole word, or inside a Django lookup such as `customer__email`,
- contains a name Django derives from it: `<field>_id`, `get_<field>_display`, the default table name, `<model>_set`, or the field's `related_name`, or
- was changed or deleted by the historical commit.

These are found by text search and Git alone. No tool under test contributes candidates, and the labeling tool never shows a prediction.

Application code is labeled first. Test files are labeled only if there is time, and always reported separately.

If a case has more than 100 application candidates, a random sample of 100 is labeled. The seed is derived from the case ID. Lines the historical commit changed and lines it did not are sampled separately, half each where both have enough. Each label then counts for as many candidates as it represents. Results state how many cases were sampled.

After a case is labeled, each tool's findings outside its candidate pool are shown for judging, without saying which tool made them, and their number is reported. For the development results this has not been done yet, so those findings are unjudged.

If a second person labels some of the same cases, without seeing the first answers, agreement is reported as a percentage and as Cohen's kappa. No second person has done so yet.

## Who assigned the labels

| Labels | Cases | Lines | File |
|---|---|---|---|
| The author | The first 3 | 50 | `datasets/labels/dev/main.jsonl` |
| An AI model | The next 27 | 1,249 | `datasets/labels/dev/ai.jsonl` |

The AI model judged each line from the code at the parent commit. It did not open the analyzer's code or output while labeling.

**These labels are not independent of the tool.** The model already knew how the analyzer works, so the two may share the same mistakes, and the scores may be better than independent labels would give. No person has checked the AI-made labels yet. Results state how many cases each labeler did.

The rules above leave some lines open. The AI-made labels follow these conventions:

- A statement over several lines is marked on the line that names the field or model.
- A keyword passed to the model's constructor, or a key later used as one, is affected. The same keyword passed to an ordinary function is not.
- A key read from a `.values()` row of the model is affected.
- Calling a function, method or property that uses the field is not. The line inside it is.
- Imports, type annotations, comments, API parameters and event names are not affected. Neither is `except Model.DoesNotExist`.
- Saving or deleting an instance of a deleted or renamed model, or running a query on it, is affected.
- An entry in a list of field names that code uses to read or write the model is affected.
- "Unsure" is used where a name reaches the model only through `locals()`, and for table and column names in exported data files.

## Scoring

- **Prediction.** The analyzer gets the code at the parent commit plus the migrations the commit adds. Its predictions for a case are the lines it marks **breaking** for that change, at any confidence. Lines it marks "needs review" are possible uses on values of unknown type. They are scored as a second, separate variant.
- **Precision** is the share of predicted lines that are affected. **Recall** is the share of affected lines that are predicted. Both pool the lines of all cases.
- **Unjudged** findings are lines outside the candidate pool, which nobody labeled. They count neither way. The tables give their number, and the precision if every one of them were wrong.
- **Migration-level recall** is the share of cases with at least one affected line in which the tool finds at least one of them.
- "Unsure" lines are left out. Findings in the pool that the sample did not include are left out too, because the weights already account for them.
- **Confidence intervals** are 95% bootstrap intervals from 2,000 resamples of commits. They do not include the uncertainty from sampling lines within a case, so they are somewhat too narrow. Tables split by operation rest on few cases, and an interval of 100% to 100% only means that no error was seen.
- The candidate pool depends on text matches, so V0 has a recall close to 100% by construction. The fair comparison is the number of false positives at similar recall.

## Reported-bug study

A separate question from precision and recall: would the tool have caught bugs that developers later had to fix? A bug qualifies if all of these hold.

- A commit added a migration that removes or renames a field or model, and left code behind that still used the old name.
- A later commit fixed that code because of the old name, as its message or change shows.
- The leftover lines are still there, word for word, in the commit that added the migration. This rules out people who only forgot to run their migrations.
- The project is not one of the benchmark repositories.
- The commit that added the migration has a parent. If the whole project arrived in one first commit, there was no change to check.
- At least one leftover line is application code. Only lines that use the old name on the right model are listed. Comments, tests and other fields with the same name are left out.

Bugs are found through GitHub's commit search, for error messages such as `Cannot resolve keyword` and `UndefinedColumn` and phrases such as "removed field". The history is then checked with text matching only, without Migrascope, so the tool has no influence on which bugs are chosen. The list is committed, with a hash, before the tool runs on any of them, and a person confirms each bug.

The list has 17 bugs from 16 projects, with SHA-256 `43a2f3f78edb6c3e843a82c1db1977ca9c58979caddaabd75dd281ec6e037dcd`.

The tool runs as it would have on the pull request: `diff` from the parent to the commit that added the migration. A bug is caught if at least one of its leftover lines is reported as breaking. Lines that only need review are counted separately. The first run is the published result, and later fixes do not change it.

Most of the projects are small, and many of the bugs were fixed within a day. This is a sample of bugs that people described in a searchable way. It leaves out bugs nobody wrote about, so it is not an estimate of how often such bugs happen.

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

**Labeler changed, after 3 cases were labeled and before anything was scored.** The rules first said that a person assigns every label. An AI model labeled the other 27 of the first 30 cases, because labeling them all by hand took too long. The choice of cases and lines did not change.

**Added after the first scored run.** The tables now show the precision if every unjudged finding were wrong. The other measures, the cases and the labels did not change. The first run is kept in `results/dev-before.md`. The number of sampled cases was corrected from 8 to 7, because one case was sampled only in its test files.

**Clarification, before any case was labeled or scored.** The rules now say when the definition of a field or model counts as affected. The dataset did not change.
