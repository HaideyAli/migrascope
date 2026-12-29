"""Scans in PostgreSQL."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

MIGRATIONS = Path(__file__).parent / "migrations"
# Any number works, as long as every process uses the same one.
_MIGRATION_LOCK = 7_203_114

type Row = dict[str, Any]


def migrate(connection: Connection[Any]) -> list[str]:
    """Apply the migrations that have not run yet, all or none."""
    applied = []
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
        connection.execute("CREATE TABLE IF NOT EXISTS applied_migrations (name text PRIMARY KEY)")
        known = {row[0] for row in connection.execute("SELECT name FROM applied_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name not in known:
                connection.execute(path.read_bytes())
                connection.execute("INSERT INTO applied_migrations VALUES (%s)", (path.name,))
                applied.append(path.name)
    return applied


class Store:
    def __init__(self, url: str) -> None:
        self.pool: ConnectionPool[Connection[Row]] = ConnectionPool(
            url, kwargs={"row_factory": dict_row}, min_size=1, max_size=5, open=False
        )

    def is_up(self) -> bool:
        with self.pool.connection(timeout=2) as connection:
            return connection.execute("SELECT 1").fetchone() is not None

    def add_scan(self, repo: str, base: str, head: str) -> tuple[Row, bool]:
        """The scan for this comparison, and whether it still has to be queued."""
        with self.pool.connection() as connection:
            created = connection.execute(
                "INSERT INTO scans (repo, base, head) VALUES (%s, %s, %s)"
                " ON CONFLICT (repo, base, head) DO UPDATE"
                " SET status = 'queued', attempts = 0, error = NULL, created_at = now(),"
                " started_at = NULL, finished_at = NULL"
                " WHERE scans.status = 'failed' RETURNING *",
                (repo, base, head),
            ).fetchone()
            if created is not None:
                return created, True
            known = connection.execute(
                "SELECT * FROM scans WHERE repo = %s AND base = %s AND head = %s",
                (repo, base, head),
            ).fetchone()
            assert known is not None
            return known, False

    def scan(self, scan_id: UUID) -> Row | None:
        with self.pool.connection() as connection:
            return connection.execute("SELECT * FROM scans WHERE id = %s", (scan_id,)).fetchone()

    def start(self, scan_id: UUID) -> Row | None:
        """None if the scan is already done, as when a job is delivered twice."""
        with self.pool.connection() as connection:
            return connection.execute(
                "UPDATE scans SET status = 'running', attempts = attempts + 1,"
                " started_at = now() WHERE id = %s AND status <> 'done' RETURNING *",
                (scan_id,),
            ).fetchone()

    def finish(self, scan_id: UUID, report: Row, *, scanned: int, reused: int) -> None:
        rows = [
            (
                scan_id, finding["status"], finding["severity"], finding["confidence"],
                finding["location"]["file"], finding["location"]["line"], finding["message"],
            )
            for change in report["changes"]
            for finding in change["findings"]
            if not finding["repeated"]
        ]  # fmt: skip
        with self.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM findings WHERE scan_id = %s", (scan_id,))
            cursor.executemany("INSERT INTO findings VALUES (%s, %s, %s, %s, %s, %s, %s)", rows)
            cursor.execute(
                "UPDATE scans SET status = 'done', finished_at = now(), verdict = %s,"
                " report = %s, files_scanned = %s, files_reused = %s, error = NULL WHERE id = %s",
                (report["verdict"], Jsonb(report), scanned, reused, scan_id),
            )

    def fail(self, scan_id: UUID, error: str) -> None:
        with self.pool.connection() as connection:
            connection.execute(
                "UPDATE scans SET status = 'failed', finished_at = now(), error = %s"
                " WHERE id = %s AND status <> 'done'",
                (error, scan_id),
            )

    def forget_delivery(self, delivery: str) -> None:
        with self.pool.connection() as connection:
            connection.execute("DELETE FROM deliveries WHERE id = %s", (delivery,))

    def is_new_delivery(self, delivery: str) -> bool:
        with self.pool.connection() as connection:
            added = connection.execute(
                "INSERT INTO deliveries (id) VALUES (%s) ON CONFLICT DO NOTHING", (delivery,)
            )
            return added.rowcount == 1
