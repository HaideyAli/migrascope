# Migrascope

A static analyzer that reads a proposed database migration and lists the application code it would break, before the migration is deployed.

**Status:** early development. There is nothing to install yet.

Planned scope for v1.0: Python, Django ORM and migrations, PostgreSQL, embedded SQL strings and `.sql` files.

## Development

Requires [uv](https://docs.astral.sh/uv/).

```
uv sync
uv run pytest
uv run ruff check .
uv run mypy
```
