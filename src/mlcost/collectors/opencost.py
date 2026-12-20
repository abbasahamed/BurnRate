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
  the same two values, so the clock crossing midnight during a run cannot finalise a day.
* **Resume point.** The source watermark is the earliest unsettled instant over all clusters
  (decision C11): every requested day is registered pending before it is fetched, a settled
  commit removes it, and a provisional or empty-provisional commit keeps it. Another day
  committing first, a crash or a clock crossing the boundary cannot move the watermark past an
  unfinished day, so a runner resuming at the watermark always settles it.
* **Windows.** An allocation's ``window`` is the enclosing query window and must be exactly the
  requested UTC day (also while the day is in progress); the pod's own ``start``/``end`` is its
  lifetime and only has to lie inside it. A contradictory window fails before any write.
* **History protection.** A finalised day is never replaced by a response that shows less
  history than what is stored (decision C13): resource-hours or the pod set fell by more than
  the tolerance, or the day is before a declared ``history_floor``. Cost differences alone are
  corrections, not loss. Explicit ``refresh_days`` with a reason override and are audited.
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
import logging
import re
import time
from collections.abc import Callable, Collection, Mapping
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
    read_watermark,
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
    """Validate the two different time ranges an allocation carries, endpoint by endpoint.

    ``window`` is the *enclosing* window the query asked for: a supplied ``start`` must be exactly
    the requested UTC day start and a supplied ``end`` exactly its end (also while the day is in
    progress; OpenCost does not clip it). ``start`` and ``end`` of the allocation are the pod's
    own *lifetime*: each supplied value must lie inside the day, ``start`` not after ``end``.
    Every supplied endpoint is checked on its own, so a one-sided window is still validated; an
    absent key is fine, but a present one must be a timezone-aware RFC 3339 string (null, a
    boolean, a number or an empty string is malformed and rejected).
    """
    window = allocation.get("window")
    if window is not None and not isinstance(window, dict):
        raise UpstreamError(f"allocation {name!r}: window must be an object")
    for key, expected in (("start", first), ("end", last)):
        if window and key in window:
            got = _parse_time(window[key], name, f"window.{key}")
            if got != expected:
                raise UpstreamError(
                    f"allocation {name!r}: window.{key} is {window[key]}, expected "
                    f"{expected:%Y-%m-%dT%H:%M:%SZ} (an allocation window is one UTC day)"
                )
    born = _parse_time(allocation["start"], name, "start") if "start" in allocation else None
    died = _parse_time(allocation["end"], name, "end") if "end" in allocation else None
    for label, value in (("start", born), ("end", died)):
        if value is not None and not first <= value <= last:
            raise UpstreamError(
                f"allocation {name!r}: lifetime {label} {allocation[label]} is outside its "
                f"window {first:%FT%TZ}..{last:%FT%TZ}"
            )
    if born is not None and died is not None and born > died:
        raise UpstreamError(f"allocation {name!r}: lifetime start is after its end")


def _parse_time(value: object, name: str, field: str = "window") -> datetime:
    if not isinstance(value, str) or not value:
        raise UpstreamError(f"allocation {name!r}: {field} must be a time string, got {value!r}")
    try:
        return require_utc(datetime.fromisoformat(value.replace("Z", "+00:00")), field)
    except ValueError as exc:
        raise UpstreamError(f"allocation {name!r} has a bad {field} time {value!r}") from exc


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
    guard: Callable[[], None] | None = None,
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
    if guard is not None:
        guard()  # may raise HistoryProtected before anything is deleted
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


# ----------------------------------------------------------------------------- resume state


def _cluster_state(cursor: Mapping[str, JsonValue], cluster: str) -> dict[str, JsonValue]:
    clusters = cursor.get("clusters")
    state = clusters.get(cluster) if isinstance(clusters, dict) else None
    return dict(state) if isinstance(state, dict) else {}


def _pending(state: Mapping[str, JsonValue]) -> dict[str, str | None]:
    raw = state.get("pending")
    if not isinstance(raw, dict):
        return {}
    return {str(day): (str(v) if isinstance(v, str) else None) for day, v in raw.items()}


def _resume_point(clusters: Mapping[str, JsonValue]) -> datetime | None:
    """The earliest instant of any cluster that is not yet settled, else its settled frontier.

    For one cluster: ``min(through, every pending day's progress)`` where a pending day that
    was never stored has its day start as progress. The source's watermark is the minimum over
    clusters, so one cluster's progress can never hide another cluster's unfinished day.
    """
    points: list[datetime] = []
    for raw in clusters.values():
        if not isinstance(raw, dict):
            continue
        mine: list[datetime] = []
        if isinstance(raw.get("through"), str):
            mine.append(datetime.fromisoformat(str(raw["through"])))
        for day, progress in _pending(raw).items():
            begin = day_start(date.fromisoformat(day))
            mine.append(max(begin, datetime.fromisoformat(progress)) if progress else begin)
        if mine:
            points.append(min(mine))
    return min(points) if points else None


def update_resume_state(
    conn: psycopg.Connection[Any],
    cluster: str,
    change: Callable[[dict[str, JsonValue], dict[str, str | None]], None],
    *,
    last: Mapping[str, JsonValue] | None = None,
    fallback: datetime,
) -> None:
    """Apply ``change(state, pending)`` to one cluster's durable state and store the watermark.

    Runs inside the caller's transaction. It first takes the source-wide advisory lock, so every
    read-modify-write of the shared cursor is serial (lock order is always day lock, then this
    one). The watermark is then recomputed from all clusters and written non-monotonically: it
    legitimately moves back when an unsettled day is registered or commits behind newer progress.
    """
    advisory_lock(conn, "opencost", "watermark")
    stored = read_watermark(conn, Source.OPENCOST)
    cursor: dict[str, JsonValue] = dict(stored.cursor) if stored else {}
    clusters_raw = cursor.get("clusters")
    clusters: dict[str, JsonValue] = dict(clusters_raw) if isinstance(clusters_raw, dict) else {}
    state = _cluster_state(cursor, cluster)
    pending = _pending(state)
    change(state, pending)
    state["pending"] = dict(sorted(pending.items()))
    clusters[cluster] = state
    cursor["clusters"] = clusters
    if last:
        cursor.update(last)
    resume = _resume_point(clusters) or fallback
    write_watermark(
        conn,
        IngestWatermark(source=Source.OPENCOST, last_success_at=resume, cursor=cursor),
        monotonic=False,
    )


# ----------------------------------------------------------------------------- history guard

log = logging.getLogger("mlcost.opencost")
SHRINK_TOLERANCE: Final = Decimal("0.05")
PROTECTED_KEPT: Final = 30


@dataclass(frozen=True, slots=True)
class Coverage:
    """How much *history* a day's rows show: usage hours and distinct pods, never money."""

    pods: int
    cpu_core_hours: Decimal
    gpu_hours: Decimal
    ram_byte_hours: Decimal

    def describe(self) -> str:
        return (
            f"{self.pods} pods, {self.cpu_core_hours} cpu core-hours, "
            f"{self.gpu_hours} gpu-hours, {self.ram_byte_hours} ram byte-hours"
        )


@dataclass(frozen=True, slots=True)
class ProtectedRefresh:
    """A re-collection that was refused because it would have replaced finalised history."""

    day: date
    cluster: str
    reason: str


class HistoryProtected(Exception):  # noqa: N818 - control flow inside one transaction, not an error
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def coverage_of(rows: Collection[K8sAllocation]) -> Coverage:
    real = [r for r in rows if r.pod != IDLE_POD]
    return Coverage(
        len({(r.namespace, r.pod) for r in real}),
        sum((r.cpu_core_hours for r in real), Decimal(0)),
        sum((r.gpu_hours for r in real), Decimal(0)),
        sum((r.ram_byte_hours for r in real), Decimal(0)),
    )


def assess_shrink(
    stored: Coverage,
    stored_pods: set[tuple[str, str]],
    new_rows: Collection[K8sAllocation],
    tolerance: Decimal,
) -> str | None:
    """Why ``new_rows`` show less history than ``stored``, or None if they do not.

    Only usage (core-, GPU- and byte-hours) and the pod set count. A price correction changes
    money but not hours, so it is never flagged; a metrics store that lost its history loses
    hours and pods together.
    """
    new = coverage_of(new_rows)
    floor = Decimal(1) - tolerance
    reasons: list[str] = []
    for label, was, now in (
        ("cpu core-hours", stored.cpu_core_hours, new.cpu_core_hours),
        ("gpu-hours", stored.gpu_hours, new.gpu_hours),
        ("ram byte-hours", stored.ram_byte_hours, new.ram_byte_hours),
    ):
        if was > 0 and now < was * floor:
            reasons.append(f"{label} fell from {was} to {now}")
    new_pods = {(r.namespace, r.pod) for r in new_rows if r.pod != IDLE_POD}
    gone = stored_pods - new_pods
    if stored_pods and Decimal(len(gone)) > Decimal(len(stored_pods)) * tolerance:
        reasons.append(f"{len(gone)} of {len(stored_pods)} stored pods are missing")
    if not reasons:
        return None
    return "less history than stored: " + "; ".join(reasons)


def finalised_coverage(
    conn: psycopg.Connection[Any], day: date, cluster: str
) -> tuple[Coverage, set[tuple[str, str]]] | None:
    """Coverage of a day's stored rows; None if none are stored or any is provisional."""
    found = conn.execute(
        """
        SELECT namespace, pod, cpu_core_hours, gpu_hours, ram_byte_hours, provisional
        FROM k8s_allocations WHERE day = %s AND cluster = %s
        """,
        (day, cluster),
    ).fetchall()
    if not found or any(row[5] for row in found):
        return None
    real = [r for r in found if r[1] != IDLE_POD]
    pods = {(r[0], r[1]) for r in real}
    coverage = Coverage(
        len(pods),
        sum((r[2] for r in real), Decimal(0)),
        sum((r[3] for r in real), Decimal(0)),
        sum((r[4] for r in real), Decimal(0)),
    )
    return coverage, pods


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
        history_floor: datetime | None = None,
        shrink_tolerance: Decimal = SHRINK_TOLERANCE,
        refresh_days: Collection[date] = (),
        refresh_reason: str = "",
        strict_history: bool = False,
    ) -> None:
        if refresh_days and not refresh_reason.strip():
            raise ValueError("refresh_days requires a refresh_reason (it is written to the audit)")
        if history_floor is not None:
            history_floor = require_utc(history_floor, "history_floor")
        self.history_floor = history_floor
        self.shrink_tolerance = shrink_tolerance
        self.refresh_days = frozenset(refresh_days)
        self.refresh_reason = refresh_reason.strip()
        self.strict_history = strict_history
        self.protected: list[ProtectedRefresh] = []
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

    def _guard(
        self,
        conn: psycopg.Connection[Any],
        day: date,
        rows: list[K8sAllocation],
        audit: dict[str, JsonValue],
        fetched_at: datetime,
    ) -> None:
        """Runs under the day lock, before anything is deleted: refuse or allow the replacement."""
        stored = finalised_coverage(conn, day, self.cluster)
        if stored is None:
            return  # nothing finalised stored: a first or provisional day is simply replaced
        coverage, pods = stored
        floor = self.history_floor
        reason: str | None = None
        if floor is not None and day_start(day) < floor:
            reason = (
                f"history floor: {day} starts before {floor.isoformat()}, "
                "the earliest instant the metrics history is trusted from"
            )
        else:
            reason = assess_shrink(coverage, pods, rows, self.shrink_tolerance)
        if reason is None:
            return
        if day in self.refresh_days:
            audit.update(
                {
                    "day": day.isoformat(),
                    "reason": self.refresh_reason,
                    "at": fetched_at.isoformat(),
                    "guard": reason,
                    "stored": coverage.describe(),
                    "new": coverage_of(rows).describe(),
                }
            )
            return
        raise HistoryProtected(reason)

    def _record_protected(
        self,
        conn: psycopg.Connection[Any],
        day: date,
        reason: str,
        snap: Snapshot,
        end: datetime,
    ) -> None:
        """Keep the stored day, report the refusal durably, and do not leave the day pending."""
        entry = ProtectedRefresh(day, self.cluster, reason)
        self.protected.append(entry)
        log.warning(
            "OpenCost history protected: %s %s kept, refresh refused (%s)",
            self.cluster,
            day,
            reason,
        )
        reached = min(end, day_start(day) + timedelta(days=1))

        def change(state: dict[str, JsonValue], pending: dict[str, str | None]) -> None:
            kept = state.get("protected")
            history = list(kept) if isinstance(kept, list) else []
            history.append(
                {"day": day.isoformat(), "reason": reason, "at": snap.fetched_at.isoformat()}
            )
            state["protected"] = history[-PROTECTED_KEPT:]
            pending.pop(day.isoformat(), None)  # the stored day is final: do not hold the watermark
            old = state.get("through")
            state["through"] = (
                max(reached, datetime.fromisoformat(old)) if isinstance(old, str) else reached
            ).isoformat()

        with conn.transaction():
            update_resume_state(conn, self.cluster, change, fallback=reached)
        if self.strict_history:
            raise CollectorError(
                f"OpenCost history protected for {self.cluster} {day}: {reason}",
                partial=None,
            )

    def collect(self, since: datetime, until: datetime) -> CollectResult:
        days = utc_days(since, until)
        end = require_utc(until, "until")
        rows_written = 0
        touched: set[date] = set()
        provisional: set[date] = set()
        empty: list[str] = []
        self.protected = []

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
                # Register every requested day as unsettled *before* any fetch, durably. A later
                # day committing first, a crash or a failed fetch then cannot move the watermark
                # past a day that is not finished.
                with conn.transaction():

                    def register(
                        state: dict[str, JsonValue], pending: dict[str, str | None]
                    ) -> None:
                        through = state.get("through")
                        frontier = (
                            datetime.fromisoformat(through) if isinstance(through, str) else None
                        )
                        for day in days:
                            # a day already behind the settled frontier is re-collected without
                            # being reopened, so a failed refresh leaves the watermark unchanged
                            if frontier is None or day_start(day) + timedelta(days=1) > frontier:
                                pending.setdefault(day.isoformat(), None)

                    update_resume_state(conn, self.cluster, register, fallback=day_start(days[0]))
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
                    audit: dict[str, JsonValue] = {}

                    def guard(
                        day: date = day,
                        rows: list[K8sAllocation] = rows,
                        audit: dict[str, JsonValue] = audit,
                        fetched_at: datetime = snap.fetched_at,
                    ) -> None:
                        self._guard(conn, day, rows, audit, fetched_at)

                    try:
                        with conn.transaction():
                            written = replace_day(
                                conn,
                                day,
                                self.cluster,
                                rows,
                                ingested_at=snap.fetched_at,
                                guard=guard,
                            )
                            if written is None:
                                continue  # a newer snapshot is already stored; change nothing
                            seen_empty: list[JsonValue] = [
                                *empty,
                                *([] if rows else [day.isoformat()]),
                            ]
                            reached = min(end, snap.cutoff, day_start(day) + timedelta(days=1))

                            def settle(
                                state: dict[str, JsonValue],
                                pending: dict[str, str | None],
                                day: date = day,
                                snap: Snapshot = snap,
                                reached: datetime = reached,
                                audit: dict[str, JsonValue] = audit,
                            ) -> None:
                                if audit:
                                    kept = state.get("refreshes")
                                    history = list(kept) if isinstance(kept, list) else []
                                    history.append(audit)
                                    state["refreshes"] = history[-PROTECTED_KEPT:]
                                key = day.isoformat()
                                if snap.provisional:
                                    before = pending.get(key)
                                    mine = max(day_start(day), reached)
                                    pending[key] = (
                                        max(mine, datetime.fromisoformat(before)).isoformat()
                                        if before
                                        else mine.isoformat()
                                    )
                                    return
                                pending.pop(key, None)
                                old = state.get("through")
                                best = (
                                    max(reached, datetime.fromisoformat(old))
                                    if isinstance(old, str)
                                    else reached
                                )
                                state["through"] = best.isoformat()

                            update_resume_state(
                                conn,
                                self.cluster,
                                settle,
                                last={
                                    "cluster": self.cluster,
                                    "through_day": day.isoformat(),
                                    "provisional": snap.provisional,
                                    "empty_days": seen_empty[-EMPTY_DAYS_KEPT:],
                                },
                                fallback=reached,
                            )
                    except HistoryProtected as refused:
                        self._record_protected(conn, day, refused.reason, snap, end)
                        continue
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
