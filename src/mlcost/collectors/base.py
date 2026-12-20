"""Collector protocol and watermark handling.

A collector reads one source for a time range, writes its raw table idempotently (re-running
the same range never creates duplicates), advances its row in ``ingest_watermarks``, and
returns a :class:`~mlcost.models.CollectResult` naming the UTC days it touched so the runner
knows which days to re-allocate. Task 2.1 (Claude Code) implements the watermark helpers.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

import psycopg

from mlcost.models import CollectResult, IngestWatermark, Source


@runtime_checkable
class Collector(Protocol):
    """One data source. ``since`` and ``until`` are timezone-aware UTC datetimes."""

    source: Source

    def collect(self, since: datetime, until: datetime) -> CollectResult:
        """Ingest ``[since, until)`` and return rows written and days touched."""
        ...


def read_watermark(conn: psycopg.Connection[Any], source: Source) -> IngestWatermark | None:
    """Return the stored watermark for ``source``, or None if it never succeeded. Task 2.1."""
    raise NotImplementedError("Task 2.1: read ingest_watermarks")


def write_watermark(conn: psycopg.Connection[Any], watermark: IngestWatermark) -> None:
    """Upsert the watermark in the caller's transaction. Task 2.1."""
    raise NotImplementedError("Task 2.1: upsert ingest_watermarks")
