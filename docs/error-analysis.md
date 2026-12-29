# Error analysis

What the analyzer got wrong on the development cases, what was fixed, and what is still wrong. The numbers come from [dev-before.md](../benchmarks/results/dev-before.md) and [dev.md](../benchmarks/results/dev.md). The rules are in [METHODOLOGY.md](../benchmarks/METHODOLOGY.md).

## Read this first

- **The "after" numbers are not a test on new data.** The fixes were chosen by reading the mistakes on these same 30 cases. The held-out projects (NetBox, Wagtail and pretix) have not been scored, and will be once.
- **Most labels are AI-made.** A person labeled 3 cases and an AI model labeled 27. The model knew how the analyzer works, so the labels are not independent of it, and no person has checked them.
- **Some findings have no label.** These are lines outside the candidate pool. They count neither way in precision, so the tables also give the precision if every one of them were wrong.

## Before and after

30 cases from 30 commits, 1,299 labeled lines.

| | Precision | Precision if unjudged are wrong | Recall | False positives | Unjudged |
|---|---|---|---|---|---|
| Keyword search | 21.4% | 21.4% | 89.5% | 915.7 | 0 |
| Regular expressions | 22.5% | 22.4% | 92.7% | 887.9 | 3 |
| Migrascope before | 82.9% (64.6% to 94.3%) | 70.0% | 83.8% (75.2% to 89.6%) | 48.1 | 52 |
| Migrascope after | 96.9% (92.3% to 99.6%) | 89.6% | 89.6% (82.5% to 94.2%) | 8.0 | 21 |

Counts are not whole numbers because 7 cases were sampled, and each sampled line stands for several. The simple tools find slightly more or about as many affected lines, but report over 100 times as many wrong ones.

## Causes that were fixed

| Cause | Effect | Fix |
|---|---|---|
| A removed table was reported on every field and keyword that belongs to it | False alarms | One finding per statement, on the line that names the model |
| Imports, type annotations and `except Model.DoesNotExist` were reported although the class still exists | False alarms | Reported only when the class itself is gone |
| A field that Django stops tracking, while its definition is still in the code, was called breaking | False alarms | The definition now needs review |
| `Q(...)` built in a variable was matched to any model the file mentions | False alarms | The query it is later passed to decides the model |
| Field names kept in a local list or dictionary, then passed with `*` or `**` | Missed | The variable is followed to where it is written |
| Dictionaries on a model whose keys are its own fields | Missed | Each key counts as a use, if most of the keys are fields |
| `save()`, `delete()` or a stored query on a removed table | Missed | These now count as using the table |
| Field names in a list imported from another file | Reported only where the list is used | Also reported where the name is written |

Each fix has a regression test that fails without it.

## Mistakes in the fixes

A code review of the first version of these fixes found that some of them could make a dangerous migration look safe, which is worse than a false alarm. It also found one such mistake that had been there all along. All of these are fixed and tested.

| Mistake | Now |
|---|---|
| A dictionary or list was read where it is created, and anything added to it later was ignored | Added names are read too. If something else may have been added, the report says so. |
| A stored `Q(...)` counted only for the queries that could be read, even if it was also passed elsewhere | If any use is unclear, every model that fits is reported with low confidence |
| A query filtered by itself sent the scanner into an endless loop, and the whole file was dropped | The loop is stopped, and a file that cannot be analyzed no longer gives "ok" |
| Two separate broken queries in one statement were reported as one | Findings are merged only within one query |
| Raw SQL such as `DROP TABLE shop_order` did not find code that uses the `Order` model (not caused by the fixes) | The models and fields behind a table or column are searched for as well |

## What each part adds

Each row switches one part off, after the fixes.

| Switched off | Precision | Recall |
|---|---|---|
| Nothing | 96.9% | 89.6% |
| Type inference | 91.8% | 32.1% |
| Import resolution | 95.7% | 85.0% |
| Aliases | 91.2% | 89.6% |
| Constants | 96.8% | 88.1% |
| Schema in SQL analysis | 96.9% | 89.6% |

Type inference does most of the work. The schema makes no difference on these cases, because almost none of the affected code is SQL. That says nothing about projects that write more SQL.

## What is still wrong

**Missed**

- API parameters and values that reach a model through `locals()` or a loop over names, as in Zulip's `update_realm`.
- Rows from `.values()` that are passed to another function and read there.
- Values whose type is unknown. Most of these are listed under "needs review" instead, which raises recall to 94.5% and lowers precision to 92.4%.
- Lists of field names used outside a query, such as the ones Saleor passes to its webhook serializer.
- SQL whose table name is a placeholder, as in `INSERT INTO {archive_table_name}`.
- A parameter annotated with the wrong type. The analyzer believes the annotation.

**Wrong**

- Fields declared by hand on a GraphQL type. The declared field has the model field's name, but its value comes from a resolver.
- The labels dictionary of a Django form, where a stale key has no effect.
- A composite field that reads two columns, when only one of them is removed.

## The reported bugs

The published result is the first run: **14 of 17 caught**. It will not change. These are the three it missed, and what happens with the current version.

| Bug | Why it was missed | Now |
|---|---|---|
| `quantum-digital-user` | The project commits its virtual environment. Its copy of Django was read as project code, so the project's own models were not recognized. | Caught. Installed packages are left out, and the report says how many files that was. |
| `ads-edulog-semester` | One pull request added a field and removed it again. The two canceled out, so code still using the field was not checked. | Caught |
| `safe-transaction-service-erc20_block_number` | An admin filter passes a dictionary to a query on an argument with no type. | Listed as needs review, not as breaking |

The current version catches 16 of the 17 ([reported_bugs_current.json](../benchmarks/results/reported_bugs_current.json)). The fixes were written after seeing the misses, so that number is not evidence of accuracy.

## Reproducing the tables

```
uv sync
uv run python -m benchmarks.evaluation --ablations
```

This downloads the two development projects and writes `benchmarks/results/dev.md`. For the earlier numbers, run it at commit `4b3727a`. That version does not have the worst-case column, and it counts one case too many as sampled.
