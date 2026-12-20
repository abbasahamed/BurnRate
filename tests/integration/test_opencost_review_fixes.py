"""Regression tests for the independent review of PR #8 (Codex, CODEX_TASK_2_1_REVIEW.md).

1. concurrent snapshot replacement double-counted a pod that moved nodes;
2. a fetch before and a commit after midnight UTC finalised an incomplete day;
3. the allocation response end was never validated.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import psycopg
import pytest

from mlcost import db
from mlcost.collectors import opencost
from mlcost.collectors.base import UpstreamError, read_watermark
from mlcost.collectors.opencost import OpenCostCollector
from mlcost.models import Source

pytestmark = pytest.mark.integration

BASE = "http://opencost.test:9003"
CLUSTER = "kind-mlcost"
DAY = date(2026, 12, 20)
SINCE = datetime(2026, 12, 20, tzinfo=UTC)
UNTIL = SINCE + timedelta(days=1)
AFTER = UNTIL + timedelta(hours=1)  # a clock well after the day, so the day is complete


def snapshot(node: str, cost: str = "1.0", name: str = "p", day: date = DAY) -> dict[str, Any]:
    start = f"{day:%Y-%m-%d}T00:00:00Z"
    end = f"{day + timedelta(days=1):%Y-%m-%d}T00:00:00Z"
    key = f"ml-train/{name}"
    return {
        "code": 200,
        "data": [
            {
                key: {
                    "name": key,
                    "properties": {"namespace": "ml-train", "pod": name, "node": node},
                    "window": {"start": start, "end": end},
                    "cpuCost": float(cost),
                    "totalCost": float(cost),
                }
            }
        ],
    }


def client_for(body: Any, gate: threading.Event | None = None) -> httpx.Client:
    def handler(_request: httpx.Request) -> httpx.Response:
        if gate is not None:
            assert gate.wait(10), "gate never opened"
        return httpx.Response(200, json=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


def collector(
    url: str, body: Any, at: datetime, gate: threading.Event | None = None
) -> OpenCostCollector:
    return OpenCostCollector(
        BASE,
        CLUSTER,
        url,
        client=client_for(body, gate),
        clock=lambda: at,
        sleep=lambda _s: None,
    )


def stored(url: str) -> list[tuple[str, Decimal, bool]]:
    with db.connect(url) as conn:
        return conn.execute(
            "SELECT node, cpu_cost, provisional FROM k8s_allocations ORDER BY node"
        ).fetchall()


@pytest.fixture
def url(database_url: str) -> str:
    db.migrate_url(database_url)
    return database_url


@pytest.fixture
def interleave(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Hold every writer right before it inserts, so two writers overlap if the code lets them.

    With serialisation the second writer cannot reach the barrier while the first holds it, so
    the wait times out and both proceed one after the other.
    """
    barrier = threading.Barrier(2, timeout=1.5)
    real = db.upsert_rows

    def slow(*args: Any, **kwargs: Any) -> int:
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(opencost.db, "upsert_rows", slow)
    return lambda: None


# ----------------------------------------------------------------------------- 1. concurrency


def run_together(*jobs: Callable[[], Any]) -> list[Any]:
    results: list[Any] = [None] * len(jobs)

    def go(i: int, job: Callable[[], Any]) -> None:
        try:
            results[i] = job()
        except Exception as exc:
            results[i] = exc

    threads = [threading.Thread(target=go, args=(i, j)) for i, j in enumerate(jobs)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    return results


@pytest.mark.parametrize("trial", range(3))
def test_overlapping_replacements_of_an_empty_day_keep_one_snapshot(
    url: str, interleave: Callable[[], None], trial: int
) -> None:
    a = collector(url, snapshot("node-a"), AFTER)
    b = collector(url, snapshot("node-b"), AFTER)
    results = run_together(lambda: a.collect(SINCE, UNTIL), lambda: b.collect(SINCE, UNTIL))
    assert not [r for r in results if isinstance(r, Exception)], results
    rows = stored(url)
    assert len(rows) == 1, rows  # the pod costs 1.0 once, never 2.0
    assert rows[0][1] == Decimal("1.000000")


def test_a_newer_snapshot_replaces_an_older_one_that_moved_the_pod(url: str) -> None:
    collector(url, snapshot("node-a"), AFTER).collect(SINCE, UNTIL)
    collector(url, snapshot("node-b"), AFTER + timedelta(minutes=5)).collect(SINCE, UNTIL)
    assert [r[0] for r in stored(url)] == ["node-b"]


def test_an_older_fetch_finishing_last_cannot_replace_a_newer_commit(url: str) -> None:
    gate = threading.Event()
    older = collector(url, snapshot("node-a", "1.0"), AFTER, gate)  # fetched first, slow
    newer = collector(url, snapshot("node-b", "2.0"), AFTER + timedelta(minutes=5))
    results = run_together(
        lambda: older.collect(SINCE, UNTIL),
        lambda: (newer.collect(SINCE, UNTIL), gate.set())[0],
    )
    assert not [r for r in results if isinstance(r, Exception)], results
    assert [(r[0], r[1]) for r in stored(url)] == [("node-b", Decimal("2.000000"))]
    assert results[0].rows_written == 0 and results[0].days_touched == frozenset()  # superseded
    assert results[1].rows_written == 1 and results[1].days_touched == {DAY}


def test_a_superseded_collector_does_not_rewind_the_watermark(url: str) -> None:
    newer_at = AFTER + timedelta(minutes=5)
    collector(url, snapshot("node-b"), newer_at).collect(SINCE, UNTIL)
    with db.connect(url) as conn:
        before = read_watermark(conn, Source.OPENCOST)
    collector(url, snapshot("node-a"), AFTER).collect(SINCE, UNTIL)  # older fetch, arrives late
    with db.connect(url) as conn:
        assert read_watermark(conn, Source.OPENCOST) == before
    assert [r[0] for r in stored(url)] == ["node-b"]


@pytest.mark.parametrize("round_", range(2))
def test_repeated_concurrent_collection_stays_idempotent(
    url: str, interleave: Callable[[], None], round_: int
) -> None:
    a = collector(url, snapshot("node-a"), AFTER)
    b = collector(url, snapshot("node-a"), AFTER)
    run_together(lambda: a.collect(SINCE, UNTIL), lambda: b.collect(SINCE, UNTIL))
    run_together(lambda: a.collect(SINCE, UNTIL), lambda: b.collect(SINCE, UNTIL))
    assert [(r[0], r[1]) for r in stored(url)] == [("node-a", Decimal("1.000000"))]


def test_different_days_do_not_block_each_other(url: str) -> None:
    other = DAY + timedelta(days=1)
    day2_since = datetime(other.year, other.month, other.day, tzinfo=UTC)
    gate = threading.Event()
    first = collector(url, snapshot("node-a"), AFTER, gate)
    second = collector(url, snapshot("node-a", day=other), AFTER + timedelta(days=1))
    results = run_together(
        lambda: first.collect(SINCE, UNTIL),
        lambda: (second.collect(day2_since, day2_since + timedelta(days=1)), gate.set())[0],
    )
    assert not [r for r in results if isinstance(r, Exception)], results
    assert len(stored(url)) == 2


def test_a_failure_after_the_lock_rolls_everything_back(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    collector(url, snapshot("node-a"), AFTER).collect(SINCE, UNTIL)
    before = stored(url)

    def boom(*_a: Any, **_k: Any) -> None:
        raise psycopg.OperationalError("disk full")

    monkeypatch.setattr(opencost, "write_watermark", boom)
    with pytest.raises(opencost.CollectorError):
        collector(url, snapshot("node-b"), AFTER + timedelta(minutes=5)).collect(SINCE, UNTIL)
    assert stored(url) == before


# ----------------------------------------------------------------------------- 2. midnight


class StepClock:
    """Returns ``first`` once, then ``later`` for every other reading."""

    def __init__(self, first: datetime, later: datetime) -> None:
        self.first, self.later, self.calls = first, later, 0

    def __call__(self) -> datetime:
        self.calls += 1
        return self.first if self.calls == 1 else self.later


def test_fetch_before_midnight_and_commit_after_stays_provisional_everywhere(url: str) -> None:
    before_midnight = UNTIL - timedelta(seconds=1)
    clock = StepClock(before_midnight, UNTIL + timedelta(seconds=1))
    c = OpenCostCollector(
        BASE, CLUSTER, url, client=client_for(snapshot("node-a")), clock=clock, sleep=lambda _: None
    )
    result = c.collect(SINCE, UNTIL)
    assert result.days_touched == {DAY}
    assert result.provisional_days == {DAY}  # the returned value says provisional ...
    assert [r[2] for r in stored(url)] == [True]  # ... and so does the stored flag
    with db.connect(url) as conn:
        mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None
    assert mark.cursor["provisional"] is True  # ... and the cursor
    assert mark.last_success_at <= before_midnight  # ... and progress never passes the fetch
    assert mark.last_success_at < UNTIL  # so a runner resuming at the watermark re-reads the day


def test_a_later_complete_refresh_clears_the_provisional_flag(url: str) -> None:
    clock = StepClock(UNTIL - timedelta(seconds=1), UNTIL + timedelta(seconds=1))
    OpenCostCollector(
        BASE,
        CLUSTER,
        url,
        client=client_for(snapshot("node-a", "1.0")),
        clock=clock,
        sleep=lambda _: None,
    ).collect(SINCE, UNTIL)
    with db.connect(url) as conn:
        resume = read_watermark(conn, Source.OPENCOST)
    assert resume is not None
    final = collector(url, snapshot("node-a", "1.5"), UNTIL + timedelta(hours=1)).collect(
        resume.last_success_at, UNTIL
    )
    assert final.provisional_days == frozenset() and final.days_touched == {DAY}
    assert [(r[1], r[2]) for r in stored(url)] == [(Decimal("1.500000"), False)]
    with db.connect(url) as conn:
        mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None and mark.last_success_at == UNTIL
    assert mark.cursor["provisional"] is False


def test_clock_is_read_once_per_day_snapshot(url: str) -> None:
    readings: list[datetime] = []

    def clock() -> datetime:
        readings.append(AFTER + timedelta(seconds=len(readings)))
        return readings[-1]

    OpenCostCollector(
        BASE, CLUSTER, url, client=client_for(snapshot("node-a")), clock=clock, sleep=lambda _: None
    ).collect(SINCE, UNTIL)
    assert len(readings) == 1


# ----------------------------------------------------------------------------- 3. windows


def body_with_window(start: str, end: str | None, **pod: Any) -> dict[str, Any]:
    body = snapshot("node-a")
    allocation = body["data"][0]["ml-train/p"]
    allocation["window"] = {"start": start} | ({"end": end} if end is not None else {})
    allocation.update(pod)
    return body


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-12-20T00:00:00Z", "2026-12-22T00:00:00Z"),  # the reviewer's overlong window
        ("2026-12-20T00:00:00Z", "2026-12-20T12:00:00Z"),  # shorter than the day
        ("2026-12-20T00:00:00Z", "2026-12-20T00:00:00Z"),  # empty
        ("2026-12-20T00:00:00Z", "2026-12-19T00:00:00Z"),  # contradictory
        ("2026-12-20T00:00:00Z", "garbage"),
        ("2026-12-19T00:00:00Z", "2026-12-21T00:00:00Z"),  # contains the day but is two days
        ("2026-12-20T00:00:00Z", "2026-12-21T00:00:00"),  # naive end
    ],
)
def test_wrong_enclosing_windows_are_rejected_before_any_replacement(
    url: str, start: str, end: str
) -> None:
    collector(url, snapshot("node-a", "1.0"), AFTER).collect(SINCE, UNTIL)
    before = stored(url)
    with pytest.raises(UpstreamError, match="window"):
        collector(url, body_with_window(start, end, cpuCost=2.0), AFTER).collect(SINCE, UNTIL)
    assert stored(url) == before


def test_pod_lifetime_outside_the_window_is_rejected(url: str) -> None:
    body = body_with_window("2026-12-20T00:00:00Z", "2026-12-21T00:00:00Z")
    body["data"][0]["ml-train/p"]["start"] = "2026-12-20T10:00:00Z"
    body["data"][0]["ml-train/p"]["end"] = "2026-12-21T06:00:00Z"
    with pytest.raises(UpstreamError, match="lifetime"):
        collector(url, body, AFTER).collect(SINCE, UNTIL)
    assert stored(url) == []


def test_a_short_pod_lifetime_inside_a_full_day_window_is_valid(url: str) -> None:
    body = body_with_window("2026-12-20T00:00:00Z", "2026-12-21T00:00:00Z")
    body["data"][0]["ml-train/p"].update(start="2026-12-20T01:40:00Z", end="2026-12-20T01:45:00Z")
    result = collector(url, body, SINCE + timedelta(hours=3)).collect(SINCE, UNTIL)
    assert result.rows_written == 1 and result.provisional_days == {DAY}  # partial day


def test_a_partial_day_response_keeps_the_full_day_enclosing_window(url: str) -> None:
    body = body_with_window("2026-12-20T00:00:00Z", "2026-12-21T00:00:00Z")
    body["data"][0]["ml-train/p"].update(start="2026-12-20T01:15:00Z", end="2026-12-20T09:26:57Z")
    assert collector(url, body, SINCE + timedelta(hours=10)).collect(SINCE, UNTIL).rows_written == 1


def test_a_missing_window_end_is_not_a_contradiction(url: str) -> None:
    body = body_with_window("2026-12-20T00:00:00Z", None)
    assert collector(url, body, AFTER).collect(SINCE, UNTIL).rows_written == 1


# ----------------------------------------------------------------------------- reconciliation


def test_postgres_sums_match_an_independent_decimal_parse_of_the_fixture(url: str) -> None:
    """Replay the real fixture twice; every component sum equals a separate Decimal parse."""
    import json
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "fixtures" / "opencost"
    text = (path / "allocation_2026-12-20_pod.json").read_text()
    source = json.loads(text, parse_float=Decimal)["data"][0]
    wanted = {
        "cpu_cost": "cpuCost",
        "gpu_cost": "gpuCost",
        "ram_cost": "ramCost",
        "pv_cost": "pvCost",
        "network_cost": "networkCost",
        "lb_cost": "loadBalancerCost",
        "total_cost": "totalCost",
    }
    expected = {
        column: sum((opencost.to_money(a[key]) for a in source.values()), Decimal(0))
        for column, key in wanted.items()
    }
    body = json.loads(text)
    for _ in range(2):
        collector(url, body, SINCE + timedelta(hours=10)).collect(SINCE, UNTIL)
    with db.connect(url) as conn:
        actual = conn.execute(
            "SELECT count(*), " + ", ".join(f"sum({c})" for c in wanted) + " FROM k8s_allocations"
        ).fetchone()
    assert actual is not None
    assert actual[0] == 53
    assert dict(zip(wanted, actual[1:], strict=True)) == expected
    print("RECONCILIATION", {k: str(v) for k, v in expected.items()})


# ----------------------------------------------------------------------------- 3b. each endpoint


def lifetime_body(**fields: Any) -> dict[str, Any]:
    body = snapshot("node-a", "99.0")
    allocation = body["data"][0]["ml-train/p"]
    allocation.pop("window", None)
    allocation.update(fields)
    return body


@pytest.mark.parametrize(
    "fields",
    [
        {"window": {"start": "2026-12-22T00:00:00Z"}},  # only a start, beyond the day
        {"window": {"end": "2026-12-19T12:00:00Z"}},  # only an end, before the day
        {"window": {"end": False}},  # a boolean is not a time
        {"window": {"start": True}},
        {"window": {"start": 0}},
        {"window": {"end": ""}},
        {"window": {"end": None}},
        {"window": {"start": "2026-12-20T00:00:00Z", "end": 5}},
        {"start": "2026-12-22T00:00:00Z"},  # lifetime begins after the day
        {"end": "2026-12-19T12:00:00Z"},  # lifetime ended before the day
        {"start": False},
        {"end": ["2026-12-20T00:00:00Z"]},
        {"window": []},
    ],
)
def test_each_supplied_endpoint_is_validated_on_its_own(url: str, fields: dict[str, Any]) -> None:
    collector(url, snapshot("node-a", "1.0"), AFTER).collect(SINCE, UNTIL)
    before = stored(url)
    with db.connect(url) as conn:
        mark = read_watermark(conn, Source.OPENCOST)
    with pytest.raises(UpstreamError):
        collector(url, lifetime_body(**fields), AFTER + timedelta(hours=1)).collect(SINCE, UNTIL)
    assert stored(url) == before
    with db.connect(url) as conn:
        assert read_watermark(conn, Source.OPENCOST) == mark


@pytest.mark.parametrize(
    "fields",
    [
        {"window": {"start": "2026-12-20T00:00:00Z"}},
        {"window": {"end": "2026-12-21T00:00:00Z"}},
        {"start": "2026-12-20T04:00:00Z"},
        {"end": "2026-12-20T05:00:00Z"},
        {"window": {"end": "2026-12-21T00:00:00Z"}, "start": "2026-12-20T04:00:00Z"},
    ],
)
def test_legitimate_one_sided_windows_are_kept(url: str, fields: dict[str, Any]) -> None:
    assert collector(url, lifetime_body(**fields), AFTER).collect(SINCE, UNTIL).rows_written == 1
