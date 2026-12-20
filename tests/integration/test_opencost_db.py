"""OpenCost collector against a real PostgreSQL: idempotency, replacement, failure, rollback."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import respx

from mlcost import db
from mlcost.collectors import base, opencost
from mlcost.collectors.base import (
    CollectorError,
    UpstreamError,
    read_watermark,
    write_watermark,
)
from mlcost.collectors.opencost import OpenCostCollector
from mlcost.models import IngestWatermark, Source

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "opencost"
BASE = "http://opencost.test:9003"
CLUSTER = "kind-mlcost"
FIXTURE_DAY = date(2026, 12, 20)
NOON = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection[Any]]:
    db.migrate_url(database_url)
    with db.connect(database_url) as connection:
        yield connection


def fixture_body() -> dict[str, Any]:
    return json.loads((FIXTURES / "allocation_2026-12-20_pod.json").read_text())  # type: ignore[no-any-return]


def day_body(day: date, **allocations: Any) -> dict[str, Any]:
    start = f"{day:%Y-%m-%d}T00:00:00Z"
    end = f"{day + timedelta(days=1):%Y-%m-%d}T00:00:00Z"
    for name, allocation in allocations.items():
        allocation.setdefault("name", name)
        allocation.setdefault("window", {"start": start, "end": end})
    return {"code": 200, "data": [allocations]}


def pod(namespace: str, name: str, node: str, cpu: str = "1.5", **extra: Any) -> dict[str, Any]:
    properties = {"namespace": namespace, "pod": name, "node": node} | extra.pop("properties", {})
    return {"properties": properties, "cpuCost": float(cpu), "totalCost": float(cpu), **extra}


def serve(per_day: dict[date, Any]) -> respx.Route:
    """Mock OpenCost: the response depends on the day in the ``window`` parameter."""

    def handler(request: httpx.Request) -> httpx.Response:
        day = date.fromisoformat(request.url.params["window"][:10])
        answer = per_day[day]
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    return respx.get(f"{BASE}/allocation").mock(side_effect=handler)


def collector(database_url: str, now: datetime = NOON, **kwargs: Any) -> OpenCostCollector:
    return OpenCostCollector(
        BASE, CLUSTER, database_url, clock=lambda: now, sleep=lambda _s: None, **kwargs
    )


def rows(conn: psycopg.Connection[Any], day: date | None = None) -> list[tuple[Any, ...]]:
    query = "SELECT day, namespace, pod, node, cpu_cost, provisional FROM k8s_allocations"
    args: tuple[Any, ...] = ()
    if day:
        query, args = query + " WHERE day = %s", (day,)
    return conn.execute(query + " ORDER BY day, namespace, pod, node", args).fetchall()


def day_range(first: date, days: int = 1) -> tuple[datetime, datetime]:
    start = datetime(first.year, first.month, first.day, tzinfo=UTC)
    return start, start + timedelta(days=days)


# ----------------------------------------------------------------------------- real fixture


@respx.mock
def test_real_fixture_is_stored_and_a_repeat_adds_nothing(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    serve({FIXTURE_DAY: fixture_body()})
    since, until = day_range(FIXTURE_DAY)
    first = collector(database_url).collect(since, until)
    assert first.rows_written == 53
    assert first.days_touched == frozenset({FIXTURE_DAY})
    assert first.provisional_days == frozenset({FIXTURE_DAY})
    stored = rows(conn)
    assert len(stored) == 53 and all(r[5] for r in stored)
    stamp = conn.execute("SELECT min(ingested_at) FROM k8s_allocations").fetchone()
    conn.commit()

    second = collector(database_url, NOON + timedelta(minutes=5)).collect(since, until)
    assert second.rows_written == 53
    assert rows(conn) == stored  # identical rows, no duplicates
    assert conn.execute("SELECT count(*) FROM k8s_allocations").fetchone() == (53,)
    newer = conn.execute("SELECT min(ingested_at) FROM k8s_allocations").fetchone()
    assert stamp is not None and newer is not None and newer[0] > stamp[0]


@respx.mock
def test_stored_values_round_trip_exactly(database_url: str, conn: psycopg.Connection[Any]) -> None:
    serve({FIXTURE_DAY: fixture_body()})
    collector(database_url).collect(*day_range(FIXTURE_DAY))
    source = json.loads(
        (FIXTURES / "allocation_2026-12-20_pod.json").read_text(), parse_float=Decimal
    )["data"][0]
    total = sum((opencost.to_money(a["totalCost"]) for a in source.values()), Decimal(0))
    assert conn.execute("SELECT sum(total_cost) FROM k8s_allocations").fetchone() == (total,)
    row = conn.execute(
        "SELECT labels, provider_id, controller_kind, cpu_core_hours FROM k8s_allocations "
        "WHERE namespace = 'ml-serve' AND pod LIKE 'churn-predictor-inference-%'"
    ).fetchone()
    assert row is not None
    assert row[0]["ml-model"] == "churn-predictor" and "ml_model" not in row[0]
    assert row[1].startswith("kind://mlcost-worker") and row[2] == "deployment"
    assert isinstance(row[3], Decimal)


@respx.mock
def test_watermark_follows_the_data(database_url: str, conn: psycopg.Connection[Any]) -> None:
    serve({FIXTURE_DAY: fixture_body()})
    collector(database_url).collect(*day_range(FIXTURE_DAY))
    mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None
    assert mark.last_success_at == NOON - timedelta(minutes=10)  # the snapshot's settled cutoff
    assert mark.cursor["through_day"] == "2026-12-20"
    assert mark.cursor["provisional"] is True
    assert read_watermark(conn, Source.MLFLOW) is None


# ----------------------------------------------------------------------------- semantics


@respx.mock
def test_idle_rows_per_node_are_kept(database_url: str, conn: psycopg.Connection[Any]) -> None:
    body = day_body(
        FIXTURE_DAY,
        **{
            "n1/__idle__": pod("", "__idle__", "n1", "2.0", properties={"namespace": None}),
            "n2/__idle__": pod("", "__idle__", "n2", "3.0", properties={"namespace": None}),
            "ml-train/job": pod("ml-train", "job", "n1"),
        },
    )
    serve({FIXTURE_DAY: body})
    result = collector(database_url).collect(*day_range(FIXTURE_DAY))
    assert result.rows_written == 3
    idle = conn.execute(
        "SELECT node, cpu_cost FROM k8s_allocations WHERE pod = '__idle__' ORDER BY node"
    ).fetchall()
    assert idle == [("n1", Decimal("2.000000")), ("n2", Decimal("3.000000"))]


@respx.mock
def test_a_pod_that_changes_node_is_replaced_not_counted_twice(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    since, until = day_range(FIXTURE_DAY)
    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "job", "n1"))})
    collector(database_url).collect(since, until)
    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "job", "n2"))})
    collector(database_url).collect(since, until)
    assert [r[3] for r in rows(conn)] == ["n2"]


@respx.mock
def test_a_vanished_pod_is_removed_when_the_day_is_recollected(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    since, until = day_range(FIXTURE_DAY)
    both = day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1"), b=pod("ml-train", "b", "n1"))
    serve({FIXTURE_DAY: both})
    collector(database_url).collect(since, until)
    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1", "9.0"))})
    collector(database_url).collect(since, until)
    assert [(r[2], r[4]) for r in rows(conn)] == [("a", Decimal("9.000000"))]


@respx.mock
def test_replacement_is_scoped_to_one_cluster_and_day(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    conn.execute(
        "INSERT INTO k8s_allocations (day, cluster, namespace, pod, node) VALUES "
        "(%s, 'other-cluster', 'ml-train', 'x', 'n1'), (%s, %s, 'ml-train', 'old', 'n1')",
        (FIXTURE_DAY, FIXTURE_DAY - timedelta(days=1), CLUSTER),
    )
    conn.commit()
    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1"))})
    collector(database_url).collect(*day_range(FIXTURE_DAY))
    assert conn.execute("SELECT count(*) FROM k8s_allocations").fetchone() == (3,)


@respx.mock
def test_an_empty_day_changes_nothing_and_is_reported(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    since, until = day_range(FIXTURE_DAY)
    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1"))})
    collector(database_url).collect(since, until)
    serve({FIXTURE_DAY: {"code": 200, "data": [{}]}})
    result = collector(database_url).collect(since, until)
    assert (result.rows_written, result.days_touched) == (0, frozenset())
    assert len(rows(conn)) == 1  # OpenCost lost its history; we keep ours
    mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None and mark.cursor["empty_days"] == ["2026-12-20"]


@respx.mock
def test_a_provisional_day_is_finalised_by_a_later_run(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    since, until = day_range(FIXTURE_DAY)
    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1", "1.0"))})
    live = collector(database_url).collect(since, until)
    assert live.provisional_days == {FIXTURE_DAY}
    assert [r[5] for r in rows(conn)] == [True]

    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1", "4.0"))})
    final = collector(database_url, until + timedelta(hours=1)).collect(since, until)
    assert final.provisional_days == frozenset() and final.days_touched == {FIXTURE_DAY}
    assert [(r[4], r[5]) for r in rows(conn)] == [(Decimal("4.000000"), False)]
    mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None and mark.last_success_at == until
    assert mark.cursor["provisional"] is False


@respx.mock
def test_multi_day_range_reports_every_touched_day(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    d1, d2, d3 = (date(2026, 12, n) for n in (18, 19, 20))
    serve(
        {
            d1: day_body(d1, a=pod("ml-train", "a", "n1")),
            d2: {"code": 200, "data": [{}]},
            d3: day_body(d3, a=pod("ml-train", "a", "n1")),
        }
    )
    result = collector(database_url).collect(*day_range(d1, 3))
    assert result.days_touched == {d1, d3}
    assert result.provisional_days == {d3}
    assert result.rows_written == 2
    assert [r[0] for r in rows(conn)] == [d1, d3]


# ----------------------------------------------------------------------------- failure


@respx.mock
def test_a_failed_day_keeps_earlier_days_and_does_not_advance_the_watermark(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    d1, d2, d3 = (date(2026, 12, n) for n in (17, 18, 19))
    serve(
        {
            d1: day_body(d1, a=pod("ml-train", "a", "n1")),
            d2: httpx.Response(503, text="overloaded"),
            d3: day_body(d3, a=pod("ml-train", "a", "n1")),
        }
    )
    with pytest.raises(UpstreamError, match="HTTP 503") as caught:
        collector(database_url, NOON + timedelta(days=5)).collect(*day_range(d1, 3))
    partial = caught.value.partial
    assert partial is not None
    assert (partial.rows_written, partial.days_touched) == (1, frozenset({d1}))
    assert [r[0] for r in rows(conn)] == [d1]  # day 3 was never fetched
    mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None
    assert mark.last_success_at == day_range(d1)[1]  # end of the last good day
    assert mark.cursor["through_day"] == "2026-12-17"


def assert_only_registered(conn: psycopg.Connection[Any]) -> None:
    """A failed first day stores no data; it leaves the day registered as unsettled, so the
    watermark resumes at the day's own start instead of vanishing."""
    mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None
    since, _ = day_range(FIXTURE_DAY)
    assert mark.last_success_at == since
    state = mark.cursor["clusters"][CLUSTER]  # type: ignore[index,call-overload]
    assert state["pending"] == {FIXTURE_DAY.isoformat(): None}  # type: ignore[index]


@respx.mock
def test_an_unreachable_opencost_on_the_first_day_writes_nothing(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    respx.get(f"{BASE}/allocation").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(UpstreamError, match="unreachable") as caught:
        collector(database_url).collect(*day_range(FIXTURE_DAY))
    assert caught.value.partial is not None and caught.value.partial.rows_written == 0
    assert rows(conn) == []
    assert_only_registered(conn)


@respx.mock
def test_a_malformed_response_is_not_stored(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    bad = day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1"))
    bad["data"][0]["a"]["cpuCost"] = "1.5"  # a string, not a number
    serve({FIXTURE_DAY: bad})
    with pytest.raises(UpstreamError, match="not a number"):
        collector(database_url).collect(*day_range(FIXTURE_DAY))
    assert rows(conn) == []
    assert_only_registered(conn)


@respx.mock
def test_a_write_failure_rolls_back_rows_and_watermark_together(
    database_url: str, conn: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    serve({FIXTURE_DAY: fixture_body()})

    def explode(_conn: Any, _watermark: IngestWatermark, **_kw: Any) -> None:
        raise psycopg.OperationalError("disk full")

    monkeypatch.setattr(opencost, "write_watermark", explode)
    with pytest.raises(CollectorError, match="database error") as caught:
        collector(database_url).collect(*day_range(FIXTURE_DAY))
    assert caught.value.partial is not None and caught.value.partial.rows_written == 0
    assert rows(conn) == []
    assert read_watermark(conn, Source.OPENCOST) is None


@respx.mock
def test_a_failed_recollection_leaves_the_previous_rows_intact(
    database_url: str, conn: psycopg.Connection[Any]
) -> None:
    since, until = day_range(FIXTURE_DAY)
    serve({FIXTURE_DAY: day_body(FIXTURE_DAY, a=pod("ml-train", "a", "n1", "1.0"))})
    collector(database_url).collect(since, until)
    before = rows(conn)
    bad = day_body(FIXTURE_DAY, b=pod("ml-train", "b", "n1"))
    bad["data"][0]["b"]["properties"] = {"namespace": "ml-train"}  # pod missing, key has none
    bad["data"][0]["c"] = pod("ml-train", "c", "n1")
    serve({FIXTURE_DAY: bad})
    with pytest.raises(UpstreamError):
        collector(database_url).collect(since, until)
    assert rows(conn) == before


# ----------------------------------------------------------------------------- watermark API


def test_watermark_never_moves_backwards(conn: psycopg.Connection[Any]) -> None:
    t1, t2 = NOON, NOON + timedelta(hours=1)
    write_watermark(
        conn, IngestWatermark(source=Source.OPENCOST, last_success_at=t1, cursor={"n": 1})
    )
    write_watermark(
        conn, IngestWatermark(source=Source.OPENCOST, last_success_at=t2, cursor={"n": 2})
    )
    write_watermark(
        conn, IngestWatermark(source=Source.OPENCOST, last_success_at=t1, cursor={"n": 3})
    )
    mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None and mark.last_success_at == t2 and mark.cursor == {"n": 2}


def test_watermark_write_belongs_to_the_callers_transaction(
    conn: psycopg.Connection[Any],
) -> None:
    with pytest.raises(RuntimeError, match="abort"), conn.transaction():
        write_watermark(conn, IngestWatermark(source=Source.OPENCOST, last_success_at=NOON))
        raise RuntimeError("abort")
    assert read_watermark(conn, Source.OPENCOST) is None
    write_watermark(conn, IngestWatermark(source=Source.OPENCOST, last_success_at=NOON))
    conn.commit()
    mark = read_watermark(conn, Source.OPENCOST)
    assert mark is not None and mark.last_success_at == NOON and mark.cursor == {}


def test_each_source_has_its_own_watermark(conn: psycopg.Connection[Any]) -> None:
    for source in (Source.OPENCOST, Source.MLFLOW):
        write_watermark(conn, IngestWatermark(source=source, last_success_at=NOON))
    assert conn.execute("SELECT count(*) FROM ingest_watermarks").fetchone() == (2,)


# ----------------------------------------------------------------------------- upsert helper


def test_upsert_rows_updates_or_skips_and_counts(conn: psycopg.Connection[Any]) -> None:
    def make(cost: str) -> dict[str, object]:
        return {
            "day": FIXTURE_DAY,
            "cluster": "c",
            "namespace": "n",
            "pod": "p",
            "node": "",
            "labels": {"ml-model": "m"},
            "cpu_cost": Decimal(cost),
        }

    keys = ("day", "cluster", "namespace", "pod", "node")
    assert db.upsert_rows(conn, "k8s_allocations", [make("1")], keys) == 1
    assert db.upsert_rows(conn, "k8s_allocations", [make("2")], keys, update=False) == 0
    assert conn.execute("SELECT cpu_cost, labels FROM k8s_allocations").fetchone() == (
        Decimal("1.000000"),
        {"ml-model": "m"},
    )
    assert db.upsert_rows(conn, "k8s_allocations", [make("3")], keys) == 1
    assert conn.execute("SELECT cpu_cost FROM k8s_allocations").fetchone() == (Decimal("3.000000"),)
    assert db.upsert_rows(conn, "k8s_allocations", [], keys) == 0


@pytest.mark.parametrize(
    "rows_, keys",
    [
        ([{"a": 1}, {"b": 2}], ["a"]),
        ([{"a": 1}], ["z"]),
        ([{"a": 1}], []),
        ([{}], ["a"]),
    ],
)
def test_upsert_rows_rejects_bad_shapes(
    conn: psycopg.Connection[Any], rows_: list[dict[str, object]], keys: list[str]
) -> None:
    with pytest.raises(ValueError):
        db.upsert_rows(conn, "k8s_allocations", rows_, keys)


def test_upsert_rows_quotes_identifiers(conn: psycopg.Connection[Any]) -> None:
    with pytest.raises(psycopg.errors.UndefinedTable):
        db.upsert_rows(conn, 'x"; DROP TABLE k8s_allocations; --', [{"a": 1}], ["a"])
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM k8s_allocations").fetchone() == (0,)


def test_base_exports_are_the_documented_interface() -> None:
    for name in (
        "Collector",
        "CollectorError",
        "UpstreamError",
        "read_watermark",
        "write_watermark",
        "utc_days",
        "day_start",
        "require_utc",
    ):
        assert hasattr(base, name)
    _: Callable[..., Any] = base.utc_days
