"""Collector protocol, UTC-day helpers and watermark handling (task 2.1, Claude Code).

A collector reads one source for a time range, writes its raw table idempotently (re-running
the same range never creates duplicates), advances its row in ``ingest_watermarks``, and
returns a :class:`~mlcost.models.CollectResult` naming the UTC days it touched so the runner
knows which days to re-allocate.

Shared rules (the full handoff is ``reports/PHASE_2_COLLECTOR_CONTRACT.md``):

* **Helpers never commit.** ``read_watermark``, ``write_watermark`` and
  :func:`mlcost.db.upsert_rows` run in the caller's transaction. A collector writes a unit of
  data and advances the watermark in the **same** transaction, so a rollback leaves both
  untouched and the watermark can never get ahead of the data.
* **The watermark only moves forward.** ``last_success_at`` is the instant up to which the
  source has been ingested. It is never moved backwards, so re-collecting an old range does
  not undo newer progress; the cursor changes only when the watermark does not go backwards.
* **Failures are loud.** A collector raises :class:`CollectorError` (or a subclass) instead of
  returning a short result. ``CollectorError.partial`` says what was committed before the
  failure, so the runner can still re-allocate those days.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

import psycopg
from psycopg.types.json import Jsonb
from pydantic import JsonValue

from mlcost.models import CollectResult, IngestWatermark, Source


class CollectorError(RuntimeError):
    """A collector could not finish. ``partial`` is what was committed before it failed."""

    def __init__(self, message: str, *, partial: CollectResult | None = None) -> None:
        super().__init__(message)
        self.partial = partial


class UpstreamError(CollectorError):
    """The data source was unreachable, unhealthy or returned something unusable."""


@runtime_checkable
class Collector(Protocol):
    """One data source. ``since`` and ``until`` are timezone-aware UTC datetimes."""

    source: Source

    def collect(self, since: datetime, until: datetime) -> CollectResult:
        """Ingest ``[since, until)`` and return rows written and days touched."""
        ...


def require_utc(value: datetime, name: str) -> datetime:
    """Return ``value`` in UTC, rejecting naive datetimes."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware (UTC), got a naive datetime")
    return value.astimezone(UTC)


def utc_days(since: datetime, until: datetime) -> list[date]:
    """The UTC days that overlap ``[since, until)``, oldest first (empty if ``until <= since``)."""
    start = require_utc(since, "since")
    end = require_utc(until, "until")
    if end <= start:
        return []
    first = start.date()
    last = (end - timedelta(microseconds=1)).date()
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def day_start(day: date) -> datetime:
    """00:00 UTC of ``day``."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def advisory_lock(conn: psycopg.Connection[Any], *parts: str) -> None:
    """Take a transaction-scoped advisory lock named by ``parts`` (released at commit/rollback).

    Call it first inside ``with conn.transaction():`` for any unit of work whose read-modify-write
    must not interleave with another writer of the same unit (for example one OpenCost day of one
    cluster). The lock is held by the transaction only, so a crashed collector never leaves one
    behind, and writers of different units never wait for each other.
    """
    key = ":".join(("mlcost", *parts))
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


def read_watermark(conn: psycopg.Connection[Any], source: Source) -> IngestWatermark | None:
    """Return the stored watermark for ``source``, or None if it never succeeded."""
    row = conn.execute(
        "SELECT source, last_success_at, cursor FROM ingest_watermarks WHERE source = %s",
        (source.value,),
    ).fetchone()
    if row is None:
        return None
    return IngestWatermark(source=Source(row[0]), last_success_at=row[1], cursor=row[2])


def write_watermark(
    conn: psycopg.Connection[Any], watermark: IngestWatermark, *, monotonic: bool = True
) -> None:
    """Upsert the watermark in the caller's transaction (it never commits).

    By default the stored ``last_success_at`` only moves forward, and the stored cursor is
    replaced only when ``watermark.last_success_at`` is not older than the stored value. An
    older write is a no-op, so a back-fill of an old range cannot rewind a live collector.

    ``monotonic=False`` stores exactly what it is given, including an earlier time. A collector
    that tracks its own unfinished work (OpenCost's pending days) uses it, under its own
    ``advisory_lock``, because "the earliest instant not yet settled" can legitimately move back
    when an older unit is registered or commits late.
    """
    cursor: dict[str, JsonValue] = watermark.cursor
    params = {
        "source": watermark.source.value,
        "at": watermark.last_success_at,
        "cursor": Jsonb(cursor),
    }
    if not monotonic:
        conn.execute(
            """
            INSERT INTO ingest_watermarks AS w (source, last_success_at, cursor)
            VALUES (%(source)s, %(at)s, %(cursor)s)
            ON CONFLICT (source) DO UPDATE SET
                cursor = EXCLUDED.cursor, last_success_at = EXCLUDED.last_success_at
            """,
            params,
        )
        return
    conn.execute(
        """
        INSERT INTO ingest_watermarks AS w (source, last_success_at, cursor)
        VALUES (%(source)s, %(at)s, %(cursor)s)
        ON CONFLICT (source) DO UPDATE SET
            cursor = CASE WHEN EXCLUDED.last_success_at >= w.last_success_at
                          THEN EXCLUDED.cursor ELSE w.cursor END,
            last_success_at = GREATEST(w.last_success_at, EXCLUDED.last_success_at)
        """,
        params,
    )
