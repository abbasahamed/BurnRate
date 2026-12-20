"""PostgreSQL access: connections, the migration runner, and upsert helpers.

The migration runner applies ``contracts/schema.sql`` (the single source of truth for the
database) idempotently:

* The whole file runs in **one transaction**, so a failure leaves the database unchanged.
* A transaction-scoped **advisory lock** serialises concurrent runners (API replicas, the
  Helm pre-upgrade Job, the CronJob), so two runners never race on ``CREATE ... IF NOT EXISTS``.
* Every statement in the schema is itself idempotent, so re-applying it is a no-op.
* The SHA-256 of the schema **file** last applied successfully is recorded in ``schema_meta``,
  so readiness checks can tell whether that file matches the running code. It does not
  inspect the live catalogue: an object dropped by hand after migration goes unnoticed, and
  because every statement is ``IF NOT EXISTS``, re-running the migration does not recreate a
  dropped constraint on an existing table. Catalogue verification, if ever needed, is a later
  addition (task 3.3 readiness).

Every connection opened here pins its session ``TimeZone`` to UTC, so ``now()``, ``::date``
and ``date_trunc`` all agree with the UTC-day rule in the contract.
"""

from __future__ import annotations

import hashlib
import importlib.resources
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from mlcost import __version__

SCHEMA_ADVISORY_LOCK_KEY: Final = 0x6D6C636F7374  # ASCII "mlcost"
"""Key for ``pg_advisory_xact_lock`` held while the schema is applied."""

_PACKAGED_SCHEMA: Final = ("contracts", "schema.sql")  # inside the installed wheel
_REPO_SCHEMA: Final = Path(__file__).resolve().parents[2] / "contracts" / "schema.sql"


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """Outcome of one :func:`migrate` call."""

    checksum: str
    previous_checksum: str | None

    @property
    def changed(self) -> bool:
        """True when the applied schema differs from the one recorded before this call."""
        return self.checksum != self.previous_checksum


def load_schema_sql() -> str:
    """Return the text of ``contracts/schema.sql``.

    Looks for the copy packaged inside the wheel first (container images), then for the
    repository file (editable installs and tests).
    """
    packaged = importlib.resources.files("mlcost").joinpath(*_PACKAGED_SCHEMA)
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8")
    if _REPO_SCHEMA.is_file():
        return _REPO_SCHEMA.read_text(encoding="utf-8")
    raise FileNotFoundError(
        "contracts/schema.sql not found in the installed package or the repository"
    )


def schema_checksum(schema_sql: str) -> str:
    """Lowercase hex SHA-256 of the schema text."""
    return hashlib.sha256(schema_sql.encode("utf-8")).hexdigest()


def _pin_utc(conn: psycopg.Connection[Any]) -> None:
    conn.execute("SET TIME ZONE 'UTC'")
    conn.commit()


def connect(database_url: str) -> psycopg.Connection[Any]:
    """Open a connection with its session time zone pinned to UTC and no open transaction."""
    conn = psycopg.connect(database_url)
    try:
        _pin_utc(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def create_pool(database_url: str, *, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    """Create and open a connection pool whose connections are pinned to UTC."""
    return ConnectionPool(
        database_url,
        min_size=min_size,
        max_size=max_size,
        configure=_pin_utc,
        open=True,
    )


def recorded_schema_checksum(conn: psycopg.Connection[Any]) -> str | None:
    """Schema-file checksum stored by the last successful migration, or None if never migrated.

    This identifies the file that was applied, not the current state of the catalogue.
    """
    row = conn.execute("SELECT to_regclass('public.schema_meta') IS NOT NULL").fetchone()
    if row is None or not row[0]:
        return None
    meta = conn.execute("SELECT schema_sha256 FROM schema_meta WHERE singleton").fetchone()
    return None if meta is None else str(meta[0])


def migrate(conn: psycopg.Connection[Any]) -> MigrationResult:
    """Apply ``contracts/schema.sql`` idempotently in one transaction.

    ``conn`` must not be inside a transaction already (otherwise the work would become a
    savepoint of the caller's transaction and only commit when the caller commits).
    """
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise RuntimeError("migrate() needs a connection with no open transaction")
    schema_sql = load_schema_sql()
    checksum = schema_checksum(schema_sql)
    with conn.transaction():
        conn.execute("SET LOCAL client_min_messages = warning")
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_ADVISORY_LOCK_KEY,))
        previous = recorded_schema_checksum(conn)
        # Passed as bytes with no parameters, so psycopg sends the file as one multi-statement
        # simple query.
        conn.execute(schema_sql.encode("utf-8"))
        conn.execute(
            """
            INSERT INTO schema_meta (singleton, schema_sha256, mlcost_version, applied_at)
            VALUES (TRUE, %s, %s, now())
            ON CONFLICT (singleton) DO UPDATE
               SET schema_sha256 = EXCLUDED.schema_sha256,
                   mlcost_version = EXCLUDED.mlcost_version,
                   applied_at = EXCLUDED.applied_at
            """,
            (checksum, __version__),
        )
    return MigrationResult(checksum=checksum, previous_checksum=previous)


def migrate_url(database_url: str) -> MigrationResult:
    """Open a connection to ``database_url``, migrate, and close it."""
    with connect(database_url) as conn:
        return migrate(conn)


def _adapt(value: object) -> object:
    """JSON-shaped values (dict, list) are stored as JSONB; everything else is passed through."""
    return Jsonb(value) if isinstance(value, dict | list) else value


def upsert_rows(
    conn: psycopg.Connection[Any],
    table: str,
    rows: Sequence[Mapping[str, object]],
    conflict_columns: Sequence[str],
    *,
    update: bool = True,
) -> int:
    """Insert ``rows`` into ``table``, updating (or skipping) on conflict. Returns rows written.

    Runs in the caller's transaction and never commits. Table and column names are composed with
    ``psycopg.sql.Identifier``; values are bound parameters (``dict`` and ``list`` become JSONB).
    Every row must have the same columns, and ``conflict_columns`` must be among them. With
    ``update=True`` every non-key column is overwritten from the new row; with ``update=False``
    existing rows are left alone (``DO NOTHING``) and only genuinely new rows are counted.
    Rows are applied in order, so a later row with the same key wins.
    """
    if not rows:
        return 0
    columns = list(rows[0])
    if not columns:
        raise ValueError("rows must have at least one column")
    if not conflict_columns or not set(conflict_columns) <= set(columns):
        raise ValueError("conflict_columns must be a non-empty subset of the row columns")
    for row in rows:
        if list(row) != columns:
            raise ValueError("every row must have the same columns in the same order")
    updated = [c for c in columns if c not in conflict_columns]
    action: sql.Composable
    if update and updated:
        assignments = sql.SQL(", ").join(
            sql.SQL("{c} = EXCLUDED.{c}").format(c=sql.Identifier(c)) for c in updated
        )
        action = sql.SQL("DO UPDATE SET {}").format(assignments)
    else:
        action = sql.SQL("DO NOTHING")
    statement = sql.SQL(
        "INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT ({keys}) {action}"
    )
    query = statement.format(
        table=sql.Identifier(table),
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in columns),
        marks=sql.SQL(", ").join(sql.Placeholder() for _ in columns),
        keys=sql.SQL(", ").join(sql.Identifier(c) for c in conflict_columns),
        action=action,
    )
    with conn.cursor() as cur:
        cur.executemany(query, [[_adapt(row[c]) for c in columns] for row in rows])
        # executemany leaves rowcount as the sum over every statement; -1 means unknown
        return max(cur.rowcount, 0)
