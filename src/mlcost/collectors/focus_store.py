"""Transaction boundary for FOCUS. No provider client is required at import time."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from mlcost.collectors import base
from mlcost.models import CostLineItem, IngestWatermark, Source

_COLUMNS = tuple(CostLineItem.model_fields)
_INSERT = sql.SQL("""
    INSERT INTO cost_line_items ({}) VALUES ({})
    ON CONFLICT (source,row_hash) DO NOTHING
    RETURNING charge_period_start,charge_period_end
""").format(
    sql.SQL(",").join(map(sql.Identifier, _COLUMNS)),
    sql.SQL(",").join(map(sql.Placeholder, _COLUMNS)),
)


def _touch(days: set[date], start: datetime, end: datetime) -> None:
    first = start.astimezone(UTC).date()
    last = (end.astimezone(UTC) - timedelta(microseconds=1)).date()
    days.update(first + timedelta(days=i) for i in range((last - first).days + 1))


def save(
    conn: psycopg.Connection[Any], source: Source, items: list[CostLineItem], stale: set[str]
) -> tuple[int, frozenset[date]]:
    """Return actual writes and the union of deleted and inserted intervals."""
    days: set[date] = set()
    if stale:
        for start, end in conn.execute(
            """
            DELETE FROM cost_line_items WHERE source=%s AND row_hash=ANY(%s)
            RETURNING charge_period_start,charge_period_end
        """,
            (source.value, list(stale)),
        ):
            _touch(days, start, end)
    written = 0
    with conn.cursor() as cur:
        for item in items:
            values = item.model_dump()
            values["tags"] = Jsonb(item.tags)
            row = cur.execute(_INSERT, values).fetchone()
            if row:
                _touch(days, *row)
                written += 1
    return written, frozenset(days)


def read(conn: psycopg.Connection[Any], source: Source) -> IngestWatermark | None:
    try:
        return base.read_watermark(conn, source)
    except NotImplementedError:
        # fb99bef ships the protocol but not the Task 2.1 implementation.
        row = conn.execute(
            "SELECT last_success_at,cursor FROM ingest_watermarks WHERE source=%s", (source.value,)
        ).fetchone()
        return (
            IngestWatermark(source=source, last_success_at=row[0], cursor=row[1]) if row else None
        )


def advance(conn: psycopg.Connection[Any], mark: IngestWatermark) -> None:
    try:
        base.write_watermark(conn, mark)
    except NotImplementedError:
        # Standalone branch compatibility until the shared implementation lands.
        conn.execute(
            """
            INSERT INTO ingest_watermarks (source,last_success_at,cursor)
            VALUES (%s,%s,%s) ON CONFLICT (source) DO UPDATE SET
            last_success_at=excluded.last_success_at,cursor=excluded.cursor
            WHERE excluded.last_success_at >= ingest_watermarks.last_success_at
        """,
            (mark.source.value, mark.last_success_at, Jsonb(mark.cursor)),
        )
