"""OpenCost ``/allocation`` collector (task 2.1, Claude Code).

For each UTC day it calls::

    GET /allocation?window=<day>T00:00:00Z,<next day>T00:00:00Z
        &aggregate=namespace,pod&accumulate=true&includeIdle=true&idleByNode=true

and maps every allocation to :class:`~mlcost.models.K8sAllocation`. What the live OpenCost
(1.122.0, ``tests/fixtures/opencost/``) really returns drives these rules:

* **Decimals.** The body is parsed with ``parse_float=Decimal``, so a number is read from its
  JSON text and never passes through a binary float. Costs are rounded once, half-even, with
  :func:`~mlcost.models.to_money`; quantities are quantised to their column scale.
* **Labels.** OpenCost sanitises keys (``ml-model`` arrives as ``ml_model``, sometimes
  ``label_ml_model``). The six contract keys are mapped back to the canonical hyphenated form;
  every other key is stored exactly as OpenCost sent it.
* **Idle.** The ``__idle__`` allocation becomes ``pod = "__idle__"``, ``namespace = "__idle__"``
  and ``node = properties.node`` (``""`` when OpenCost gives none). OpenCost 1.122 returns one
  cluster-level idle row and ignores ``idleByNode``; a version that returns one idle row per
  node is stored as one row per node, never merged (``node`` is part of the primary key).
* **Provider identity.** ``kind://docker/<cluster>/<node>`` is normalised to the contract's
  ``kind://<node>`` so billing rows can join on plain string equality. AWS ``aws:///<az>/<id>``
  and GCP ``gce://...`` are kept as reported; empty values become NULL.
* **Provisional.** Each day is one :class:`Snapshot` with a single fetch instant read before
  the request. The day is complete only if it ended at least ``SETTLE_S`` (10 minutes) before
  that instant; otherwise rows are stored with ``provisional = TRUE``, the day is in
  ``CollectResult.provisional_days``, the cursor says so, and ``last_success_at`` is the
  snapshot's cutoff, never later than the fetch and never past the day. All four come from
  the same two values, so the clock crossing midnight during a run cannot finalise a day, and a
  resuming runner re-reads the day until a later fetch settles it.
* **Windows.** An allocation's ``window`` is the enclosing query window and must be exactly the
  requested UTC day (also while the day is in progress); the pod's own ``start``/``end`` is its
  lifetime and only has to lie inside it. A contradictory window fails before any write.
* **Replace, not append, under a lock.** A re-collected day *replaces* that day's rows for the
  cluster, in one transaction with its watermark. The transaction first takes an advisory lock
  on (cluster, day), so two collectors never interleave their stale-row delete and insert (the
  unique key includes ``node``, so the database alone cannot arbitrate), and a snapshot fetched
  earlier than the one already stored is dropped instead of overwriting it
  (``ingested_at`` is the snapshot's fetch instant; clocks are assumed NTP-synchronised). Upsert
  alone could leave a stale row under an old node key next to the new one and count the pod
  twice. An **empty** response never deletes anything: OpenCost may have lost its history, so
  existing rows are kept.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Final

import httpx
import psycopg
from pydantic import JsonValue, ValidationError

from mlcost import db
from mlcost.collectors.base import (
    CollectorError,
    UpstreamError,
    advisory_lock,
    day_start,
    require_utc,
    utc_days,
    write_watermark,
)
from mlcost.models import (
    IDLE_POD,
    CollectResult,
    IngestWatermark,
    K8sAllocation,
    Source,
    to_money,
)

ALLOCATION_PATH: Final = "/allocation"
CANONICAL_LABELS: Final = frozenset(
    {"ml-model", "ml-experiment", "ml-team", "ml-stage", "ml-run-id", "ml-env"}
)
IDLE_NAMESPACE: Final = IDLE_POD
RETRY_STATUS: Final = frozenset({429, 500, 502, 503, 504})
SETTLE_S: Final = 600.0
"""A day counts as complete only once its end is at least this far behind the fetch instant
(two 5-minute OpenCost samples), so a fetch right after midnight is still provisional."""
EMPTY_DAYS_KEPT: Final = 30
"""How many recent empty days the watermark cursor remembers."""

_KIND_PROVIDER_ID = re.compile(r"^kind://docker/[^/]+/(?P<node>[^/]+)$")
_QUANT_6 = Decimal("0.000001")
_QUANT_2 = Decimal("0.01")


# ----------------------------------------------------------------------------- parsing


def canonical_label_key(key: str) -> str:
    """Map an OpenCost-sanitised key back to the contract key; other keys are unchanged."""
    lowered = key.lower()
    for candidate in (lowered, lowered.removeprefix("label_")):
        hyphenated = candidate.replace("_", "-")
        if hyphenated in CANONICAL_LABELS:
            return hyphenated
    return key


def canonical_labels(raw: object) -> dict[str, str]:
    """Canonicalise a label map. If two spellings of one contract key collide, the exact
    hyphenated key wins, then ``ml_x``, then ``label_ml_x``, so the result is deterministic."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise UpstreamError(f"allocation labels must be an object, got {type(raw).__name__}")

    def rank(key: str) -> int:
        return 0 if key in CANONICAL_LABELS else (2 if key.lower().startswith("label_") else 1)

    labels: dict[str, str] = {}
    for key in sorted(raw, key=lambda k: (rank(k), k)):
        canonical = canonical_label_key(key)
        value = raw[key]
        if value is None:
            continue
        labels.setdefault(canonical, str(value))
    return labels


def normalise_provider_id(value: object) -> str | None:
    """``kind://docker/<cluster>/<node>`` becomes ``kind://<node>``; blanks become None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    kind = _KIND_PROVIDER_ID.match(text)
    return f"kind://{kind.group('node')}" if kind else text


def _text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _number(allocation: Mapping[str, Any], key: str, name: str) -> Decimal:
    value = allocation.get(key, 0)
    if value is None:
        return Decimal(0)
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise UpstreamError(f"allocation {name!r}: {key} is not a number: {value!r}")
    if isinstance(value, Decimal) and not value.is_finite():
        raise UpstreamError(f"allocation {name!r}: {key} is not finite")
    return Decimal(value)


def _quantity(allocation: Mapping[str, Any], key: str, name: str, quantum: Decimal) -> Decimal:
    try:
        return _number(allocation, key, name).quantize(quantum, rounding=ROUND_HALF_EVEN)
    except InvalidOperation as exc:
        raise UpstreamError(f"allocation {name!r}: {key} is out of range") from exc


def _money(allocation: Mapping[str, Any], key: str, name: str) -> Decimal:
    try:
        return to_money(_number(allocation, key, name))
    except ValueError as exc:
        raise UpstreamError(f"allocation {name!r}: {key}: {exc}") from exc


def parse_allocation(
    name: str, allocation: Mapping[str, Any], day: date, cluster: str, provisional: bool
) -> K8sAllocation:
    """Map one OpenCost allocation to a :class:`K8sAllocation` (``cluster`` is configured)."""
    properties = allocation.get("properties") or {}
    if not isinstance(properties, dict):
        raise UpstreamError(f"allocation {name!r}: properties must be an object")
    is_idle = IDLE_POD in name.split("/") or allocation.get("name") == IDLE_POD
    namespace = _text(properties.get("namespace"))
    pod = _text(properties.get("pod"))
    if is_idle:
        namespace, pod = namespace or IDLE_NAMESPACE, IDLE_POD
    elif not namespace or not pod:
        head, _, tail = name.partition("/")  # aggregate=namespace,pod names are "<ns>/<pod>"
        namespace, pod = namespace or (head if tail else None), pod or (tail or None)
    if not namespace or not pod:
        raise UpstreamError(f"allocation {name!r} has no namespace and pod")
    try:
        return K8sAllocation(
            day=day,
            cluster=cluster,
            namespace=namespace,
            pod=pod,
            node=_text(properties.get("node")) or "",
            provider_id=normalise_provider_id(properties.get("providerID")),
            controller_kind=_text(properties.get("controllerKind")),
            controller=_text(properties.get("controller")),
            labels=canonical_labels(properties.get("labels")),
            cpu_core_hours=_quantity(allocation, "cpuCoreHours", name, _QUANT_6),
            gpu_hours=_quantity(allocation, "gpuHours", name, _QUANT_6),
            ram_byte_hours=_quantity(allocation, "ramByteHours", name, _QUANT_2),
            cpu_cost=_money(allocation, "cpuCost", name),
            gpu_cost=_money(allocation, "gpuCost", name),
            ram_cost=_money(allocation, "ramCost", name),
            pv_cost=_money(allocation, "pvCost", name),
            network_cost=_money(allocation, "networkCost", name),
            lb_cost=_money(allocation, "loadBalancerCost", name),
            total_cost=_money(allocation, "totalCost", name),
            provisional=provisional,
        )
    except ValidationError as exc:
        raise UpstreamError(f"allocation {name!r} is outside the contract: {exc}") from exc


_ADDITIVE = (
    "cpu_core_hours",
    "gpu_hours",
    "ram_byte_hours",
    "cpu_cost",
    "gpu_cost",
    "ram_cost",
    "pv_cost",
    "network_cost",
    "lb_cost",
    "total_cost",
)


def merge_duplicates(rows: list[K8sAllocation]) -> list[K8sAllocation]:
    """Sum rows that share one identity (day, cluster, namespace, pod, node).

    OpenCost should not return duplicates, but an upsert would silently keep only the last one
    and drop dollars. Summing keeps every dollar; the first row's labels and ids win.
    """
    merged: dict[tuple[str, str, str], K8sAllocation] = {}
    for row in rows:
        key = (row.namespace, row.pod, row.node)
        first = merged.get(key)
        if first is None:
            merged[key] = row
            continue
        sums = {f: getattr(first, f) + getattr(row, f) for f in _ADDITIVE}
        merged[key] = first.model_copy(update=sums)
    return list(merged.values())


def parse_allocation_response(
    body: object, day: date, cluster: str, provisional: bool
) -> list[K8sAllocation]:
    """Parse a decoded ``/allocation`` body for one UTC day. Empty windows give ``[]``."""
    if not isinstance(body, dict):
        raise UpstreamError("OpenCost returned something other than a JSON object")
    if body.get("code") != 200:
        raise UpstreamError(f"OpenCost reported code {body.get('code')!r}: {body.get('message')}")
    data = body.get("data")
    if data is None:
        return []
    if not isinstance(data, list) or len(data) > 1:
        raise UpstreamError("expected one accumulated step in OpenCost data")
    step = data[0] if data else {}
    if not isinstance(step, dict):
        raise UpstreamError("OpenCost step must be an object")
    first = day_start(day)
    last = first + timedelta(days=1)
    rows: list[K8sAllocation] = []
    for name, allocation in step.items():
        if not isinstance(allocation, dict):
            raise UpstreamError(f"allocation {name!r} must be an object")
        _check_windows(str(name), allocation, first, last)
        rows.append(parse_allocation(str(name), allocation, day, cluster, provisional))
    return merge_duplicates(rows)


def _check_windows(
    name: str, allocation: Mapping[str, Any], first: datetime, last: datetime
) -> None:
    """Validate the two different time ranges an allocation carries.

    ``window`` is the *enclosing* window the query asked for: it must be exactly the requested
    UTC day, also on a day still in progress (OpenCost does not clip it to now). ``start`` and
    ``end`` are the pod's own *lifetime* inside that window: any shorter span is fine, one that
    reaches outside the window or runs backwards is not. A missing field is not a contradiction.
    """
    window = allocation.get("window")
    if window is not None and not isinstance(window, dict):
        raise UpstreamError(f"allocation {name!r}: window must be an object")
    win_start, win_end = first, last
    if window:
        if window.get("start"):
            win_start = _parse_time(window["start"], name)
            if win_start != first:
                raise UpstreamError(
                    f"allocation {name!r}: window starts {window['start']}, expected "
                    f"{first:%Y-%m-%dT%H:%M:%SZ}"
                )
        if window.get("end"):
            win_end = _parse_time(window["end"], name)
            if win_end != last:
                raise UpstreamError(
                    f"allocation {name!r}: window ends {window['end']}, expected "
                    f"{last:%Y-%m-%dT%H:%M:%SZ} (an allocation window is one UTC day)"
                )
    born = _parse_time(allocation["start"], name) if allocation.get("start") else None
    died = _parse_time(allocation["end"], name) if allocation.get("end") else None
    if (born and born < win_start) or (died and died > win_end) or (born and died and born > died):
        raise UpstreamError(
            f"allocation {name!r}: lifetime {allocation.get('start')}..{allocation.get('end')} "
            f"is outside its window {win_start:%FT%TZ}..{win_end:%FT%TZ}"
        )


def _parse_time(value: object, name: str) -> datetime:
    try:
        return require_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")), "window")
    except ValueError as exc:
        raise UpstreamError(
            f"allocation {name!r} has a bad window/lifetime time {value!r}"
        ) from exc


# ----------------------------------------------------------------------------- HTTP


def _reject_constant(text: str) -> Any:
    raise ValueError(f"non-finite number {text}")


def window_for(day: date) -> str:
    """The OpenCost ``window`` value for one UTC day: ``<start>,<end>`` in RFC 3339."""
    start = day_start(day)
    return f"{start:%Y-%m-%dT%H:%M:%SZ},{start + timedelta(days=1):%Y-%m-%dT%H:%M:%SZ}"


def _wall_clock() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One consistent OpenCost response for one UTC day.

    ``fetched_at`` is read **once**, before the request is sent, so the data is at least that
    new. ``cutoff = fetched_at - settle`` is the instant the snapshot is trusted up to: the day
    is complete only if it ended at or before the cutoff. Row flags, ``provisional_days``, the
    watermark cursor and ``last_success_at`` all derive from these two values and never from a
    later clock reading, so a commit after midnight cannot finalise a day fetched before it.
    """

    day: date
    rows: list[K8sAllocation]
    fetched_at: datetime
    cutoff: datetime

    @property
    def provisional(self) -> bool:
        return day_start(self.day) + timedelta(days=1) > self.cutoff


def fetch_snapshot(
    base_url: str,
    day: date,
    cluster: str,
    timeout_s: float = 30,
    *,
    retries: int = 3,
    backoff_s: float = 0.5,
    client: httpx.Client | None = None,
    clock: Callable[[], datetime] = _wall_clock,
    sleep: Callable[[float], None] = time.sleep,
    settle_s: float = SETTLE_S,
) -> Snapshot:
    """Fetch one UTC day of per-pod allocations as a :class:`Snapshot`.

    Connection errors, timeouts and 429/5xx responses are retried up to ``retries`` times with
    exponential backoff; other 4xx responses, a non-200 OpenCost ``code``, malformed bodies and
    contradictory windows fail immediately with :class:`UpstreamError`. Nothing here touches
    the database.
    """
    fetched_at = require_utc(clock(), "clock")
    cutoff = fetched_at - timedelta(seconds=settle_s)
    provisional = day_start(day) + timedelta(days=1) > cutoff
    owns_client = client is None
    http = client or httpx.Client(timeout=timeout_s)
    url = base_url.rstrip("/") + ALLOCATION_PATH
    params = {
        "window": window_for(day),
        "aggregate": "namespace,pod",
        "accumulate": "true",
        "includeIdle": "true",
        "idleByNode": "true",
    }
    try:
        for attempt in range(retries + 1):
            last_try = attempt == retries
            try:
                response = http.get(url, params=params, timeout=timeout_s)
            except httpx.HTTPError as exc:
                if last_try:
                    raise UpstreamError(
                        f"OpenCost unreachable at {url} after {attempt + 1} attempts: "
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
            else:
                if response.status_code == 200:
                    rows = _decode(response, day, cluster, provisional)
                    return Snapshot(day, rows, fetched_at, cutoff)
                if response.status_code not in RETRY_STATUS or last_try:
                    raise UpstreamError(
                        f"OpenCost {url} answered HTTP {response.status_code}"
                        f" after {attempt + 1} attempt(s): {response.text[:200]}"
                    )
            sleep(backoff_s * 2**attempt)
    finally:
        if owns_client:
            http.close()
    raise AssertionError("unreachable")  # pragma: no cover


def fetch_allocations(
    base_url: str,
    day: date,
    cluster: str,
    timeout_s: float = 30,
    *,
    retries: int = 3,
    backoff_s: float = 0.5,
    client: httpx.Client | None = None,
    clock: Callable[[], datetime] = _wall_clock,
    sleep: Callable[[float], None] = time.sleep,
    settle_s: float = SETTLE_S,
) -> list[K8sAllocation]:
    """The rows of :func:`fetch_snapshot` (same retry and validation rules)."""
    return fetch_snapshot(
        base_url,
        day,
        cluster,
        timeout_s,
        retries=retries,
        backoff_s=backoff_s,
        client=client,
        clock=clock,
        sleep=sleep,
        settle_s=settle_s,
    ).rows


def _decode(
    response: httpx.Response, day: date, cluster: str, provisional: bool
) -> list[K8sAllocation]:
    try:
        body = json.loads(response.text, parse_float=Decimal, parse_constant=_reject_constant)
    except ValueError as exc:
        raise UpstreamError(f"OpenCost returned invalid JSON: {exc}") from exc
    return parse_allocation_response(body, day, cluster, provisional)


# ----------------------------------------------------------------------------- database

_ROW_COLUMNS = (
    "day",
    "cluster",
    "namespace",
    "pod",
    "node",
    "provider_id",
    "controller_kind",
    "controller",
    "labels",
    "cpu_core_hours",
    "gpu_hours",
    "ram_byte_hours",
    "cpu_cost",
    "gpu_cost",
    "ram_cost",
    "pv_cost",
    "network_cost",
    "lb_cost",
    "total_cost",
    "provisional",
)
IDENTITY: Final = ("day", "cluster", "namespace", "pod", "node")
"""The approved five-column identity of ``k8s_allocations``."""


def replace_day(
    conn: psycopg.Connection[Any],
    day: date,
    cluster: str,
    rows: list[K8sAllocation],
    *,
    ingested_at: datetime,
) -> int | None:
    """Replace one (day, cluster) with ``rows``; return rows written, or None if superseded.

    Must run inside the caller's transaction (it never commits). The first statement takes a
    transaction-scoped advisory lock on (cluster, day), so two writers of the same day run one
    after the other and the stale-row delete of one can never interleave with the insert of
    the other. Under the lock, a snapshot **fetched earlier than** the one already stored
    (``ingested_at`` is the snapshot's fetch instant) is dropped and None is returned, so a slow
    older fetch cannot overwrite newer data. No rows means no change (see the module docstring).
    """
    if not rows:
        return 0
    advisory_lock(conn, "opencost", cluster, day.isoformat())
    newest = conn.execute(
        "SELECT max(ingested_at) FROM k8s_allocations WHERE day = %s AND cluster = %s",
        (day, cluster),
    ).fetchone()
    if newest is not None and newest[0] is not None and newest[0] > ingested_at:
        return None
    keys = [(r.namespace, r.pod, r.node) for r in rows]
    namespaces = [k[0] for k in keys]
    pods = [k[1] for k in keys]
    nodes = [k[2] for k in keys]
    conn.execute(
        """
        DELETE FROM k8s_allocations
        WHERE day = %s AND cluster = %s
          AND (namespace, pod, node) NOT IN (
              SELECT * FROM unnest(%s::text[], %s::text[], %s::text[]))
        """,
        (day, cluster, namespaces, pods, nodes),
    )
    payload = []
    for row in rows:
        values = row.model_dump(mode="python")
        payload.append({c: values[c] for c in _ROW_COLUMNS} | {"ingested_at": ingested_at})
    return db.upsert_rows(conn, "k8s_allocations", payload, IDENTITY)


class OpenCostCollector:
    """Upserts OpenCost allocations into ``k8s_allocations`` one UTC day at a time.

    Each day is fetched first (no transaction open), then its rows and the watermark are
    written in one transaction. A failure on day N leaves days before N committed and day N
    untouched; the exception carries what was committed in ``.partial``.
    """

    source = Source.OPENCOST

    def __init__(
        self,
        base_url: str,
        cluster: str,
        database_url: str,
        *,
        timeout_s: float = 30,
        retries: int = 3,
        backoff_s: float = 0.5,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] = _wall_clock,
        sleep: Callable[[float], None] = time.sleep,
        settle_s: float = SETTLE_S,
    ) -> None:
        self.settle_s = settle_s
        self.base_url = base_url
        self.cluster = cluster
        self.database_url = database_url
        self.timeout_s = timeout_s
        self.retries = retries
        self.backoff_s = backoff_s
        self.client = client
        self.clock = clock
        self.sleep = sleep

    def collect(self, since: datetime, until: datetime) -> CollectResult:
        days = utc_days(since, until)
        end = require_utc(until, "until")
        rows_written = 0
        touched: set[date] = set()
        provisional: set[date] = set()
        empty: list[str] = []

        def partial() -> CollectResult:
            return CollectResult(
                source=self.source,
                rows_written=rows_written,
                days_touched=frozenset(touched),
                provisional_days=frozenset(provisional),
            )

        if not days:
            return partial()
        try:
            with db.connect(self.database_url) as conn:
                for day in days:
                    snap = fetch_snapshot(
                        self.base_url,
                        day,
                        self.cluster,
                        self.timeout_s,
                        retries=self.retries,
                        backoff_s=self.backoff_s,
                        client=self.client,
                        clock=self.clock,
                        sleep=self.sleep,
                        settle_s=self.settle_s,
                    )
                    rows = snap.rows
                    with conn.transaction():
                        written = replace_day(
                            conn, day, self.cluster, rows, ingested_at=snap.fetched_at
                        )
                        if written is None:
                            continue  # a newer snapshot is already stored; change nothing
                        # Progress comes from the snapshot's own cutoff, never a later clock
                        # reading, and never passes this day: later days are not ingested yet.
                        reached = min(end, snap.cutoff, day_start(day) + timedelta(days=1))
                        seen_empty: list[JsonValue] = [*empty, *([] if rows else [day.isoformat()])]
                        cursor: dict[str, JsonValue] = {
                            "cluster": self.cluster,
                            "through_day": day.isoformat(),
                            "provisional": snap.provisional,
                            "empty_days": seen_empty[-EMPTY_DAYS_KEPT:],
                        }
                        write_watermark(
                            conn,
                            IngestWatermark(
                                source=self.source, last_success_at=reached, cursor=cursor
                            ),
                        )
                    if rows:
                        rows_written += written
                        touched.add(day)
                        if snap.provisional:
                            provisional.add(day)
                    else:
                        empty.append(day.isoformat())
        except CollectorError as exc:
            exc.partial = partial()
            raise
        except psycopg.Error as exc:
            raise CollectorError(
                f"database error while collecting OpenCost: {exc}", partial=partial()
            ) from exc
        return partial()
