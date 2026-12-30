# Migrascope

Migrascope reads the database migrations in a pull request and lists the application code they would break, before you deploy.

It covers Python code that uses Django models, Django and PostgreSQL migrations, SQL inside Python strings, and `.sql` files. It only parses text: it never imports or runs your code, and it needs no database.

**Status:** early. See [Accuracy](#accuracy) for what has been measured so far.

## Example

A pull request renames `Customer.email` to `contact_email` and updates the model and one query. This is the report, shortened to two of its four findings:

```
$ migrascope diff --base main
This migration breaks code that is still in use.
1 new migration, 1 relevant change. 4 breaking, 2 resolved.

Rename column shop_customer.email to contact_email
  shop/migrations/0002_rename_email.py:7

  Breaking (4)
    shop/reports.py:6  [critical severity, high confidence]
      > SELECT c.email, SUM(o.total)
      uses column email, which is renamed
      path: column shop_customer.email -> line shop/reports.py:6
    shop/views.py:12  [critical severity, medium confidence]
      > return JsonResponse({"email": customer.email, "name": customer.name})
      uses field email, which is renamed
      path: column shop_customer.email -> field shop.Customer.email -> function shop/views.py::show_customer -> line shop/views.py:12
```

The same project has an `Employee.email`, which is not reported because it is a different column. To try this yourself, run `python scripts/make_demo.py demo` in a clone of this repository, then `migrascope diff --project demo --base main --head breaking`.

## Install

Migrascope needs Python 3.12 or newer, and Git.

```
pip install git+https://github.com/HaideyAli/migrascope
```

## Use

| Command | What it does |
|---|---|
| `migrascope diff --base main` | Checks the migrations your branch adds |
| `migrascope analyze --migration shop/migrations/0002_rename.py` | Checks one migration against the current code |
| `migrascope explain shop_customer.email` | Lists everything that uses a table or column |
| `migrascope index` | Scans the project and prints counts |
| `migrascope init` | Writes a `migrascope.toml` with the default settings |

Add `--format json` or `--format markdown` for other output, or `--sarif <file>` for code scanning and editors. `--fail-on` decides what counts as a failure. The exit code is 0 if the check passes, 1 if it fails, and 2 if the analysis could not run.

### In GitHub Actions

```yaml
on: pull_request
permissions:
  contents: read
jobs:
  migrations:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: HaideyAli/migrascope@main
```

The report appears in the job summary, and findings appear next to the changed lines.

| Input | What it does |
|---|---|
| `fail-on` | What fails the check: `breaking` (the default), `risk`, `never`, or a severity from `critical` to `low` |
| `upload-sarif` | Set to `true` to list the findings under the repository's Security tab as well. The job then also needs `security-events: write`. |
| `base`, `head`, `project` | What to compare, if not the pull request in the current directory |

## What the results mean

| Status | Meaning |
|---|---|
| Breaking | The new code still uses something the migration removes. |
| Deploy-order risk | The new code is ready, but the version running now fails if the migration runs before it is replaced. |
| Needs review | The code uses the changed thing, or may use it, and a person has to decide. |
| Resolved | Only the old code used it. |

Severity says how bad the outcome is, and confidence says how sure Migrascope is. They are separate: a certain problem can be minor.

| Confidence | Meaning |
|---|---|
| High | The exact table and column are known. |
| Medium | The type of a variable was inferred. |
| Low | Several readings are possible, or part of the name is computed. |

## How it works

```mermaid
flowchart LR
    M[Migrations] -->|replay| S[Schema before and after]
    C[Python and SQL files] -->|parse| R[References with types]
    S --> E[Impact engine]
    R --> E
    E --> O[Report, annotations, SARIF]
    R <-->|results that still hold| K[(Cache)]
```

1. Replays the migration history to learn the schema before and after the change.
2. Finds the Django models, and works out what variables hold from assignments, annotations, loops and return values.
3. Scans the new code against the new schema with the removed names put back and marked as removed. Any use of one of those is code that breaks.
4. Scans the old code too, to find what fails if the migration runs before the new version is live.
5. Saves each file's result with everything the scan looked up outside that file. The next run uses it again only if all of that is still the same. Results are kept in your user cache folder. `--no-cache` turns this off.

## Accuracy

**Reported bugs.** Migrascope ran once on 17 bugs from 16 open-source projects, where a migration left code behind that a later commit had to fix. It caught **14 of 17**. This is not an estimate of how often it catches bugs in general: the bugs are ones that people described in a searchable way, mostly in small projects.

**Development benchmark.** 30 migrations from Zulip and Saleor, 1,299 labeled lines:

| | Precision | Recall | False positives |
|---|---|---|---|
| Keyword search | 21.4% | 89.5% | 916 |
| Regular expressions | 22.5% | 92.7% | 888 |
| Migrascope, first run | 82.9% | 83.8% | 48 |
| Migrascope, after fixing the mistakes found | 96.9% | 89.6% | 8 |

Precision is the share of reported lines that really break. Recall is the share of breaking lines that are reported, out of the lines that a text search and the original commit point to.

- The last row is measured on the same cases the fixes came from, so expect lower numbers on other projects. Three more projects are held back for a single final test, which has not been run.
- The author labeled 3 of the cases and an AI model labeled 27. No person has checked the AI-made labels yet.
- 21 findings in the last row have no label. If all of them were wrong, precision would be 89.6%. For the first run it would be 70.0%, with 52 such findings.

The rules are in [METHODOLOGY.md](benchmarks/METHODOLOGY.md), and the mistakes that remain are in the [error analysis](docs/error-analysis.md).

## Speed

Median times from replaying 20 consecutive commits of each project on a laptop. A repeat scan starts from the results that the commit before left behind.

| Project | Lines | Full scan | Repeat scan | Slowest 5% of repeat scans |
|---|---|---|---|---|
| Zulip | 401,613 | 22.5 s | 2.4 s (89% less) | from 6.2 s |
| Saleor | 800,866 | 34.1 s | 4.5 s (87% less) | from 32.6 s |

- Repeat scans found exactly the same as full scans on all 40 commits.
- A commit that changes something most files depend on is nearly as slow as a full scan.
- Checking one migration gains much less, 11% on Zulip and 17% on Saleor, because `migrascope diff` only scans files that mention a changed name to begin with.

[speed.md](benchmarks/results/speed.md) has every measurement, with memory use and the cost of building the cache. To repeat it, run `python -m benchmarks.speed zulip saleor`.

## Compared with Ripple

[Ripple](https://github.com/yashpb5005/ripple) also reports what a PostgreSQL change breaks, from the other side: it records the queries that apps have run and tests them against a copy of the schema.

| | Migrascope | Ripple |
|---|---|---|
| Reads | Source code and migrations | Recorded queries and a SQL migration |
| Needs | A Git repository | A PostgreSQL copy of the schema, and recorded queries |
| Code that has not run yet | Covered | Not covered until it has run |
| Apps in other languages, or outside the repository | Not covered | Covered, if they use the same database |
| Points to | A file and line | An app and its query |
| Django models and migrations | Understood | Seen as the SQL they produce |
| Certainty | Inferred from the code | PostgreSQL itself accepts or rejects the query |

They answer different questions, and a team with many apps on one database could use both. This table is based on Ripple's documentation for version 0.2.0. The two have not been compared on the same cases.

## Limitations

- Only Django and PostgreSQL are supported.
- Types are followed through simple code only. A value that passes through a container, a third-party library or dynamic code often has an unknown type. Uses on such values are reported with low confidence.
- Field names computed at run time cannot be checked. The report lists the places where this happens in the files it reads. Files that never mention a changed name are skipped, and the report says how many.
- Migrations are only read from folders named `migrations`. SQL migrations kept elsewhere, such as `db/migrate/`, are not seen.
- Two Django projects in one repository that share app names are treated as one.
- Templates, JavaScript and API clients are not read.
- Installed packages inside the project, such as a committed virtual environment, are left out.
- `RunPython` functions and custom migration operations are not interpreted. The report says so when a migration has one.
- An empty report is not proof that a migration is safe.

## Future work

SQLAlchemy and Alembic, other databases, JavaScript and TypeScript clients, and comments on pull requests.

## Development

Requires [uv](https://docs.astral.sh/uv/).

```
uv sync
uv run pytest -n auto
uv run ruff check .
uv run mypy
```

## License

[MIT](LICENSE)
