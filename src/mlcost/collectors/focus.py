"""Shared FOCUS normaliser. Task 2.2 (Codex).

Maps a provider's billing frame onto :class:`~mlcost.models.CostLineItem` using the column map
and aliases in ``contracts/focus_columns.md`` (``mlcost.models.FOCUS_COLUMN_ALIASES``). Rows
missing a required column are returned as dead letters with a reason, never dropped silently.

Contract note: BUILD_PLAN section 8.3 typed this function as returning
``list[CostLineItem]``, while task 2.2 also requires a dead-letter list. Task 0.1 resolved
this by returning :class:`FocusNormaliseResult`, which carries both.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

import polars as pl

from mlcost.models import (
    AWS_USER_TAG_PREFIX,
    FOCUS_COLUMN_ALIASES,
    FOCUS_COLUMNS,
    FOCUS_REQUIRED_COLUMNS,
    CollectResult,
    CostLineItem,
    IngestWatermark,
    Source,
    to_money,
)


@dataclass(frozen=True, slots=True)
class RejectedRow:
    """A source row that could not be normalised."""

    row_index: int
    reason: str
    raw: dict[str, object]


@dataclass(frozen=True, slots=True)
class FocusNormaliseResult:
    """Normalised rows plus the dead-letter list."""

    items: list[CostLineItem] = field(default_factory=list)
    rejected: list[RejectedRow] = field(default_factory=list)


def object_frame(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """Keep Python Decimal, datetime and nested maps intact across heterogeneous files."""
    keys = dict.fromkeys(k for row in rows for k in row)
    return pl.DataFrame([pl.Series(k, [row.get(k) for row in rows], dtype=pl.Object) for k in keys])


def _canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return None if value is None else str(value)


def row_hash(row: Mapping[str, Any]) -> str:
    """Hash the complete original row, including extra provider columns."""
    data = json.dumps(_canonical(row), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _pairs(pairs: Iterable[tuple[Any, Any]]) -> dict[str, str]:
    tags: dict[str, str] = {}
    for key, value in pairs:
        if not isinstance(key, str) or isinstance(value, (dict, list)):
            raise ValueError("invalid tag")
        if value is None:
            continue
        name = key.lower().removeprefix(AWS_USER_TAG_PREFIX)
        if (
            not name
            or "\x00" in name
            or "\x00" in str(value)
            or (name in tags and tags[name] != str(value))
        ):
            raise ValueError("ambiguous tag")
        tags[name] = str(value)
    return tags


def tags_from(value: Any) -> dict[str, str]:
    if isinstance(value, str):
        value = json.loads(value, parse_float=Decimal)
    if isinstance(value, Mapping):
        return _pairs(value.items())
    if isinstance(value, list):
        return _pairs(_tag_pair(x) for x in value)
    raise ValueError("invalid tags")


def _tag_pair(x: Any) -> tuple[Any, Any]:
    if not isinstance(x, (tuple, list, Mapping)) or len(x) != 2:
        raise ValueError("invalid tag pair")
    return (x["key"], x["value"]) if isinstance(x, Mapping) else (x[0], x[1])


def utc_time(value: Any) -> datetime:
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if stamp.utcoffset() is None:
        raise ValueError("timestamp requires timezone")
    return stamp.astimezone(UTC)


def _item(row: dict[str, Any], source: Source) -> CostLineItem:
    columns = {k.casefold(): v for k, v in row.items()}
    fields: dict[str, Any] = {}
    for name, field_name in FOCUS_COLUMNS.items():
        values = (columns.get(alias.casefold()) for alias in (name, *FOCUS_COLUMN_ALIASES[name]))
        value = next((v for v in values if v is not None and v != ""), None)
        if value is None:
            if name in FOCUS_REQUIRED_COLUMNS:
                raise ValueError(f"missing {name}")
            continue
        if field_name in ("billed_cost", "effective_cost", "list_cost"):
            value = to_money(value)
        elif field_name == "consumed_quantity":
            value = Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)
        elif field_name.startswith("charge_period_"):
            value = utc_time(value)
        elif field_name == "tags":
            value = tags_from(value)
        elif field_name == "charge_category":
            legacy = not (columns.get("chargecategory") or columns.get("charge_category"))
            aliases = (
                {"refund": "Credit", "discount": "Credit", "fee": "Purchase"} if legacy else {}
            )
            value = aliases.get(str(value).casefold(), str(value).title())
        elif field_name == "billing_currency":
            value = str(value).upper()
        else:
            value = str(value)
            if not value.strip() or "\x00" in value:
                raise ValueError(f"invalid {name}")
        fields[field_name] = value
    if source == Source.AWS_FOCUS:
        resource = fields.get("resource_id", "")
        ec2 = fields["service_name"].casefold() in {
            "amazon elastic compute cloud",
            "amazon ec2",
            "ec2",
        }
        instance = ec2 and fields.get("service_category", "Compute").casefold() == "compute"
        zone = columns.get("availabilityzone") or columns.get("availability_zone")
        match = re.fullmatch(r"(?:arn:[^:]+:ec2:[^:]+:[^:]+:instance/)?(i-[0-9a-f]+)", resource)
        canonical = re.fullmatch(r"aws:///([a-z0-9-]+-[0-9]+[a-z])/i-[0-9a-f]+", resource)
        if (
            not match
            and not canonical
            and (instance or resource.startswith(("i-", "aws:///")) or ":instance/" in resource)
        ):
            raise ValueError(
                "Unresolved AWS instance identity: supply valid ResourceId and AvailabilityZone"
            )
        if canonical and zone and zone != canonical[1]:
            raise ValueError("Unresolved AWS instance identity: conflicting AvailabilityZone")
        if match and not re.fullmatch(r"[a-z0-9-]+-[0-9]+[a-z]", str(zone)):
            raise ValueError("Unresolved AWS instance identity: supply AvailabilityZone")
        if match:
            fields["resource_id"] = f"aws:///{zone}/{match[1]}"
    original = row.get("ExportRow") if source == Source.GCP_BILLING else None
    return CostLineItem(
        source=source, row_hash=row_hash(original if isinstance(original, dict) else row), **fields
    )


class SnapshotError(RuntimeError):
    """Only fixed operator-safe diagnostics, never raw provider input."""


def _interval(row: dict[str, Any]) -> tuple[datetime, datetime]:
    def stamp(name: str) -> datetime:
        keys = {key.casefold() for key in (name, *FOCUS_COLUMN_ALIASES[name])}
        times = {
            utc_time(v) for k, v in row.items() if k.casefold() in keys and v not in (None, "")
        }
        if len(times) != 1:
            raise ValueError(f"Missing or ambiguous {name}")
        return times.pop()

    start, end = stamp("ChargePeriodStart"), stamp("ChargePeriodEnd")
    if end <= start:
        raise ValueError("Invalid charge interval")
    return start, end


def normalise_focus_frame(
    df: pl.DataFrame,
    source: Source,
    provider: str,
    *,
    windows: list[tuple[datetime, datetime]] | None = None,
) -> FocusNormaliseResult:
    """ProviderName is required even when the caller supplies a provider hint."""
    result = FocusNormaliseResult()
    for i, row in enumerate(df.iter_rows(named=True)):
        try:
            if windows is not None:
                start, end = _interval(row)
                if not any(a < end and start < b for a, b in windows):
                    continue
            item = _item(row, source)
            # Validate straddling rows, but retain charge-start ownership for backfills.
            if windows is None or any(a <= item.charge_period_start < b for a, b in windows):
                result.items.append(item)
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            result.rejected.append(RejectedRow(i, reason, row))
    return result


class FocusCollector:
    """One authoritative AWS export or detailed GCP table per source and database."""

    def __init__(
        self,
        source: Source,
        database_url: str,
        *,
        uri: str = "",
        project: str = "",
        dataset: str = "",
        table: str = "",
        client: Any = None,
        track_gke: bool = True,
        maximum_bytes_billed: int | None = None,
    ) -> None:
        if source not in (Source.AWS_FOCUS, Source.GCP_BILLING):
            raise ValueError("Expected AWS FOCUS or GCP billing")
        if source == Source.AWS_FOCUS and not uri:
            raise ValueError("AWS export URI required")
        self.source = source
        self.database_url = database_url
        self.uri = uri
        self.table = (project, dataset, table)
        self.client = client
        self.track_gke = track_gke
        self.maximum_bytes_billed = maximum_bytes_billed
        self.rejected: list[RejectedRow] = []

    def collect(self, since: datetime, until: datetime) -> CollectResult:
        """A rejected row fails this batch, leaving the previous snapshot intact."""
        from . import base

        self.rejected = []
        start, end = utc_time(since), utc_time(until)
        if end <= start:
            return CollectResult(source=self.source, rows_written=0)
        try:
            return self._collect(start, end)
        except Exception as exc:
            # Task 2.1 supplies CollectorError. A single transaction means no
            # partial commits. Never render a provider exception or raw row here.
            error = getattr(base, "CollectorError", None)
            message = (
                f"{len(self.rejected)} rejected billing rows; inspect collector.rejected"
                if self.rejected
                else f"{self.source.value} collection failed ({type(exc).__name__})"
            )
            if isinstance(exc, SnapshotError):
                message = str(exc)
            elif any("Unresolved AWS instance" in r.reason for r in self.rejected):
                message += " (unresolved AWS instance: verify ResourceId and AvailabilityZone)"
            if error is None:
                raise RuntimeError(message) from None
            raise error(
                message, partial=CollectResult(source=self.source, rows_written=0)
            ) from None

    def _collect(self, start: datetime, end: datetime) -> CollectResult:
        from mlcost.db import connect

        from . import focus_store
        from .focus_aws import snapshot
        from .focus_gcp import read_gcp_billing

        with connect(self.database_url) as conn:
            conn.autocommit = True
            before = focus_store.read(conn, self.source)
            old = before.cursor if before else {}
            if self.source == Source.AWS_FOCUS:
                items, stale, cursor = snapshot(
                    self.uri, start, end, old, self.client, self.rejected
                )
            else:
                table = ".".join(self.table)
                if old and old.get("table") != table:
                    raise ValueError("GCP watermark belongs to a different export")
                frame = read_gcp_billing(
                    *self.table,
                    start,
                    until=end,
                    client=self.client,
                    track_gke=self.track_gke,
                    maximum_bytes_billed=self.maximum_bytes_billed,
                )
                result = normalise_focus_frame(frame, self.source, "Google Cloud")
                self.rejected = result.rejected
                items, stale = result.items, set()
                if len({item.row_hash for item in items}) != len(items):
                    raise SnapshotError(
                        "Ambiguous duplicate billing rows: supply unique source IDs"
                    )
                cursor = {
                    "table": table,
                    "until": max(end, utc_time(old.get("until", end))).isoformat(),
                }
            if self.rejected:
                raise ValueError(
                    f"{len(self.rejected)} rejected billing rows; inspect collector.rejected"
                )
            # Do provider I/O outside a transaction. Serialize writers including
            # first ingestion, then reject a snapshot based on a superseded cursor.
            with conn.transaction():
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))", ("mlcost:" + self.source.value,)
                )
                if focus_store.read(conn, self.source) != before:
                    raise SnapshotError(
                        "Concurrent billing collection changed the watermark; retry"
                    )
                written, days = focus_store.save(conn, self.source, items, stale)
                now = datetime.now(UTC)
                reached = min(end, now)
                if before:
                    reached = max(reached, before.last_success_at)
                focus_store.advance(
                    conn,
                    IngestWatermark(source=self.source, last_success_at=reached, cursor=cursor),
                )
        return CollectResult(
            source=self.source,
            rows_written=written,
            days_touched=days,
            provisional_days=frozenset(day for day in days if day >= now.date()),
        )
