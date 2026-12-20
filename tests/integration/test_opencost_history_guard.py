"""Historical data protection for OpenCost (maintenance branch on PR #8).

A finalised day must not be replaced by a response that is missing history (for example after a
Prometheus restart that lost its TSDB), while legitimate corrections still go through.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from mlcost import db
from mlcost.collectors.base import CollectorError, read_watermark
from mlcost.collectors.opencost import OpenCostCollector
from mlcost.models import Source

pytestmark = pytest.mark.integration

BASE = "http://opencost.test:9003"
D20 = date(2026, 12, 20)
D21 = date(2026, 12, 21)
T20 = datetime(2026, 12, 20, tzinfo=UTC)
T21 = T20 + timedelta(days=1)
T22 = T21 + timedelta(days=1)
LATE = T22 + timedelta(hours=2)  # every day in these tests is finalised by then
CLUSTER = "kind-mlcost"


def pod(
    day: date, name: str, cpu_h: str = "24", ram_h: str = "1000000000", cost: str = "2.0"
) -> dict[str, Any]:
    nxt = day + timedelta(days=1)
    return {
        "name": f"ml-train/{name}",
        "properties": {"namespace": "ml-train", "pod": name, "node": "n1"},
        "window": {"start": f"{day}T00:00:00Z", "end": f"{nxt}T00:00:00Z"},
        "cpuCoreHours": float(cpu_h),
        "ramByteHours": float(ram_h),
        "cpuCost": float(cost),
        "totalCost": float(cost),
    }


def body(day: date, *pods: dict[str, Any]) -> dict[str, Any]:
    return {"code": 200, "data": [{p["name"]: p for p in pods}]}


FULL = {D20: body(D20, pod(D20, "a"), pod(D20, "b", cost="3.0"), pod(D20, "c", cost="1.0"))}


class Upstream:
    def __init__(self, bodies: dict[date, Any]) -> None:
        self.bodies = dict(bodies)

    def client(self) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            day = date.fromisoformat(request.url.params["window"][:10])
            return httpx.Response(200, json=self.bodies[day])

        return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def url(database_url: str) -> str:
    db.migrate_url(database_url)
    return database_url


def make(url: str, upstream: Upstream, at: datetime = LATE, **kwargs: Any) -> OpenCostCollector:
    return OpenCostCollector(
        BASE, CLUSTER, url, client=upstream.client(), clock=lambda: at, sleep=lambda _s: None,
        retries=0, **kwargs,
    )  # fmt: skip


def snapshot(url: str) -> tuple[Any, Any]:
    with db.connect(url) as conn:
        rows = conn.execute(
            "SELECT day, pod, cpu_core_hours, cpu_cost, provisional FROM k8s_allocations "
            "ORDER BY day, pod"
        ).fetchall()
        mark = read_watermark(conn, Source.OPENCOST)
    return rows, mark


def stable(url: str) -> tuple[Any, Any]:
    """Rows, resume point and per-cluster progress, without the durable protection report."""
    rows, mark = snapshot(url)
    state = {k: v for k, v in mark.cursor["clusters"][CLUSTER].items() if k not in REPORTS}
    return rows, (mark.last_success_at, state)


REPORTS = ("protected", "refreshes")


def ingest_full(url: str) -> Upstream:
    upstream = Upstream(FULL)
    make(url, upstream).collect(T20, T21)
    return upstream


# ------------------------------------------------------------------ the protected cases


def test_a_truncated_response_cannot_replace_a_finalised_day(url: str) -> None:
    upstream = ingest_full(url)
    before = stable(url)
    # Prometheus lost its history: the same pods reappear with only a few hours of samples
    upstream.bodies[D20] = body(
        D20, pod(D20, "a", "3", "100000000", "0.25"), pod(D20, "b", "3", "100000000", "0.4"),
        pod(D20, "c", "3", "100000000", "0.1"),
    )  # fmt: skip
    c = make(url, upstream, LATE + timedelta(hours=1))
    result = c.collect(T20, T21)
    assert stable(url) == before  # rows and watermark byte-for-byte unchanged
    assert result.rows_written == 0 and result.days_touched == frozenset()
    assert [p.day for p in c.protected] == [D20]
    assert "core-hours" in c.protected[0].reason and c.protected[0].cluster == CLUSTER


def test_a_missing_pod_set_is_protected_even_when_hours_per_pod_look_normal(url: str) -> None:
    upstream = ingest_full(url)
    before = stable(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a"))  # b and c vanished (two thirds of the pods)
    c = make(url, upstream, LATE + timedelta(hours=1))
    c.collect(T20, T21)
    assert stable(url) == before and [p.day for p in c.protected] == [D20]


def test_the_protection_is_logged_and_recorded_durably(
    url: str, caplog: pytest.LogCaptureFixture
) -> None:
    upstream = ingest_full(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", "1", "1000", "0.1"))
    with caplog.at_level(logging.WARNING, logger="mlcost.opencost"):
        make(url, upstream, LATE + timedelta(hours=1)).collect(T20, T21)
    assert any("protected" in r.message.lower() for r in caplog.records)
    _, mark = snapshot(url)
    kept = mark.cursor["clusters"][CLUSTER]["protected"]
    assert kept[-1]["day"] == "2026-12-20" and "core-hours" in kept[-1]["reason"]


def test_strict_mode_fails_loudly_and_changes_nothing(url: str) -> None:
    upstream = ingest_full(url)
    before = stable(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", "1", "1000", "0.1"))
    with pytest.raises(CollectorError, match="protect") as caught:
        make(url, upstream, LATE + timedelta(hours=1), strict_history=True).collect(T20, T21)
    assert caught.value.partial is not None and caught.value.partial.rows_written == 0
    assert stable(url) == before


def test_a_protected_day_does_not_block_later_days_or_the_watermark(url: str) -> None:
    upstream = ingest_full(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", "1", "1000", "0.1"))
    upstream.bodies[D21] = body(D21, pod(D21, "a"), pod(D21, "b"))
    c = make(url, upstream, T22 + timedelta(hours=5))
    result = c.collect(T20, T22)
    assert result.days_touched == {D21} and [p.day for p in c.protected] == [D20]
    rows, mark = snapshot(url)
    assert {r[0] for r in rows} == {D20, D21} and mark.last_success_at == T22
    assert mark.cursor["clusters"][CLUSTER]["pending"] == {}  # nothing stuck behind the guard
    assert [r[2] for r in rows if r[0] == D20] == [Decimal("24")] * 3  # D20 still the original


# ------------------------------------------------------------------ what must NOT be blocked


@pytest.mark.parametrize("cost", ["0.5", "9.0"])
def test_a_cost_correction_with_unchanged_usage_is_not_data_loss(url: str, cost: str) -> None:
    upstream = ingest_full(url)  # costs 2.0 / 3.0 / 1.0
    upstream.bodies[D20] = body(D20, pod(D20, "a", cost=cost), pod(D20, "b", cost=cost),
                                pod(D20, "c", cost=cost))  # fmt: skip
    c = make(url, upstream, LATE + timedelta(hours=1))
    assert c.collect(T20, T21).rows_written == 3
    assert not c.protected
    assert {r[3] for r in snapshot(url)[0]} == {Decimal(cost)}


def test_small_usage_jitter_within_tolerance_is_accepted(url: str) -> None:
    upstream = ingest_full(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", "23.5"), pod(D20, "b", "24"), pod(D20, "c"))
    c = make(url, upstream, LATE + timedelta(hours=1))
    assert c.collect(T20, T21).rows_written == 3 and not c.protected


def test_more_data_and_new_pods_are_accepted(url: str) -> None:
    upstream = ingest_full(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", "30"), pod(D20, "b"), pod(D20, "c"),
                                pod(D20, "d"))  # fmt: skip
    c = make(url, upstream, LATE + timedelta(hours=1))
    assert c.collect(T20, T21).rows_written == 4 and not c.protected


def test_a_provisional_day_may_be_replaced_by_a_smaller_snapshot(url: str) -> None:
    upstream = Upstream({D20: body(D20, pod(D20, "a", "24"), pod(D20, "b", "24"))})
    make(url, upstream, T20 + timedelta(hours=20)).collect(T20, T21)  # stored provisional
    upstream.bodies[D20] = body(D20, pod(D20, "a", "5"))  # smaller: OpenCost restarted, say
    c = make(url, upstream, T20 + timedelta(hours=21))
    assert c.collect(T20, T21).rows_written == 1 and not c.protected


def test_a_first_collection_of_a_day_has_nothing_to_protect(url: str) -> None:
    c = make(url, Upstream(FULL))
    assert c.collect(T20, T21).rows_written == 3 and not c.protected


# ------------------------------------------------------------------ explicit refresh


def test_an_explicit_refresh_replaces_the_protected_day_and_is_audited(url: str) -> None:
    upstream = ingest_full(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", "3", "100000000", "0.25"))
    c = make(url, upstream, LATE + timedelta(hours=1), refresh_days={D20},
             refresh_reason="restored TSDB verified against backup, ticket 42")  # fmt: skip
    assert c.collect(T20, T21).rows_written == 1 and not c.protected
    rows, mark = snapshot(url)
    assert [r[1] for r in rows] == ["a"]  # the stale b and c are gone: a real replacement
    audit = mark.cursor["clusters"][CLUSTER]["refreshes"][-1]
    assert audit["day"] == "2026-12-20" and "ticket 42" in audit["reason"]


def test_a_refresh_for_another_day_does_not_unlock_this_one(url: str) -> None:
    upstream = ingest_full(url)
    before = stable(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", "1", "1000", "0.1"))
    c = make(url, upstream, LATE + timedelta(hours=1), refresh_days={D21}, refresh_reason="x")
    c.collect(T20, T21)
    assert stable(url) == before and [p.day for p in c.protected] == [D20]


def test_refresh_days_require_a_reason(url: str) -> None:
    with pytest.raises(ValueError, match="reason"):
        make(url, Upstream(FULL), refresh_days={D20})


# ------------------------------------------------------------------ explicit history floor


def test_days_before_a_declared_history_floor_are_protected_whatever_they_look_like(
    url: str,
) -> None:
    upstream = ingest_full(url)
    before = stable(url)
    # an apparently harmless correction, but the metrics store was replaced mid-day on Dec 21
    upstream.bodies[D20] = body(D20, pod(D20, "a"), pod(D20, "b"), pod(D20, "c", cost="1.5"))
    floor = T21 + timedelta(hours=7)
    c = make(url, upstream, LATE + timedelta(hours=1), history_floor=floor)
    c.collect(T20, T21)
    assert stable(url) == before
    assert "history floor" in c.protected[0].reason


def test_the_day_containing_the_floor_is_protected_and_later_days_are_not(url: str) -> None:
    upstream = Upstream({D20: FULL[D20], D21: body(D21, pod(D21, "a"), pod(D21, "b"))})
    make(url, upstream, T22 + timedelta(hours=5)).collect(T20, T22)
    before = stable(url)
    floor = T21 + timedelta(hours=7)  # inside Dec 21
    upstream.bodies[D21] = body(D21, pod(D21, "a", cost="9"), pod(D21, "b", cost="9"))
    c = make(url, upstream, T22 + timedelta(hours=9), history_floor=floor)
    c.collect(T21, T22)
    assert stable(url) == before and [p.day for p in c.protected] == [D21]
    upstream.bodies[D21 + timedelta(days=1)] = body(T22.date(), pod(T22.date(), "a"))
    later = make(url, upstream, T22 + timedelta(days=2), history_floor=floor)
    assert later.collect(T22, T22 + timedelta(days=1)).rows_written == 1 and not later.protected


def test_a_floor_can_be_overridden_by_an_explicit_refresh(url: str) -> None:
    upstream = ingest_full(url)
    upstream.bodies[D20] = body(D20, pod(D20, "a", cost="7"))
    c = make(url, upstream, LATE + timedelta(hours=1), history_floor=T21,
             refresh_days={D20}, refresh_reason="reviewed")  # fmt: skip
    assert c.collect(T20, T21).rows_written == 1 and not c.protected


# ------------------------------------------------------------------ monitoring history loss


def test_prometheus_history_loss_scenario_end_to_end(url: str) -> None:
    """Two settled days, Prometheus is replaced at Dec 22 09:00, the runner then re-collects."""
    upstream = Upstream({
        D20: body(D20, pod(D20, "a"), pod(D20, "b"), pod(D20, "c")),
        D21: body(D21, pod(D21, "a"), pod(D21, "b"), pod(D21, "c")),
    })  # fmt: skip
    make(url, upstream, T22 + timedelta(hours=1)).collect(T20, T22)
    good = snapshot(url)
    # after the switch OpenCost only knows samples since 09:00 of the next day
    d22 = T22.date()
    upstream.bodies = {
        D20: body(D20),  # nothing at all: already handled by the empty-response rule
        D21: body(D21, pod(D21, "a", "1", "1000", "0.05"), pod(D21, "b", "1", "1000", "0.05")),
        d22: body(d22, *(pod(d22, n, "9", "900000000", "0.9") for n in "abc")),
    }  # fmt: skip
    c = make(
        url, upstream, T22 + timedelta(days=1, hours=1), history_floor=T22 + timedelta(hours=9)
    )
    c.collect(T20, T22 + timedelta(days=1))  # a runner replaying everything from Dec 20
    rows, mark = snapshot(url)
    assert [r for r in rows if r[0] in (D20, D21)] == [r for r in good[0] if r[0] in (D20, D21)]
    assert {p.day for p in c.protected} == {D21}  # D20 is empty (kept); D21 truncated (protected)
    assert any(r[0] == d22 for r in rows)  # the day containing the floor is new: stored, flagged
    assert mark.cursor["clusters"][CLUSTER]["pending"] == {}
