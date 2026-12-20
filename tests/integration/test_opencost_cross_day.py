"""Cross-day resume guarantee (Codex final review of PR #8, blocker 1).

The durable watermark must never move past a day that is not settled, whatever the commit
order, a crash, or a clock that crosses the settlement boundary during one request.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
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


def at(day: datetime, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return day + timedelta(hours=hh, minutes=mm, seconds=ss)


def body(day: date, cost: str = "1.0", node: str = "n1") -> dict[str, Any]:
    key = "ml-train/p"
    nxt = day + timedelta(days=1)
    return {
        "code": 200,
        "data": [
            {
                key: {
                    "name": key,
                    "properties": {"namespace": "ml-train", "pod": "p", "node": node},
                    "window": {"start": f"{day}T00:00:00Z", "end": f"{nxt}T00:00:00Z"},
                    "cpuCost": float(cost),
                    "totalCost": float(cost),
                }
            }
        ],
    }


EMPTY = {"code": 200, "data": [{}]}


class Server:
    """Serves one body per requested day; a day can be gated or made to fail."""

    def __init__(self, bodies: dict[date, Any]) -> None:
        self.bodies = bodies
        self.gates: dict[date, threading.Event] = {}
        self.fail: set[date] = set()

    def client(self) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            day = date.fromisoformat(request.url.params["window"][:10])
            gate = self.gates.get(day)
            if gate is not None:
                assert gate.wait(10), "gate never opened"
            if day in self.fail:
                return httpx.Response(500, text="boom")
            return httpx.Response(200, json=self.bodies[day])

        return httpx.Client(transport=httpx.MockTransport(handler))


class Clock:
    def __init__(self, *readings: datetime) -> None:
        self.readings = list(readings)

    def __call__(self) -> datetime:
        return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]


def make(
    url: str, server: Server, clock: Callable[[], datetime], cluster: str = "kind-mlcost"
) -> OpenCostCollector:
    return OpenCostCollector(
        BASE,
        cluster,
        url,
        client=server.client(),
        clock=clock,
        sleep=lambda _s: None,
        retries=0,
    )


@pytest.fixture
def url(database_url: str) -> str:
    db.migrate_url(database_url)
    return database_url


@pytest.fixture
def connection(url: str) -> Iterator[Any]:
    with db.connect(url) as conn:
        yield conn


def mark(url: str) -> datetime:
    with db.connect(url) as conn:
        w = read_watermark(conn, Source.OPENCOST)
    assert w is not None
    return w.last_success_at


def flags(url: str) -> dict[date, bool]:
    with db.connect(url) as conn:
        return dict(
            conn.execute("SELECT day, bool_and(provisional) FROM k8s_allocations GROUP BY day")
        )


def run(*jobs: Callable[[], Any]) -> list[Any]:
    out: list[Any] = [None] * len(jobs)

    def go(i: int, job: Callable[[], Any]) -> None:
        try:
            out[i] = job()
        except Exception as exc:
            out[i] = exc

    threads = [threading.Thread(target=go, args=(i, j)) for i, j in enumerate(jobs)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    return out


def resume_and_settle(url: str, server: Server, cluster: str = "kind-mlcost") -> datetime:
    """What the future runner does: resume at the stored watermark, a clock well after."""
    since = mark(url)
    late = at(T22, 1)
    make(url, server, Clock(late), cluster).collect(since, T22)
    return mark(url)


# ---------------------------------------------------------------- reported scenario 1


def test_a_later_day_committing_first_cannot_move_the_watermark_past_an_unfinished_day(
    url: str,
) -> None:
    server = Server({D20: body(D20), D21: body(D21)})
    server.gates[D20] = threading.Event()
    slow = make(url, server, Clock(at(T21, 0, 9, 59)))  # Dec 20 fetched just before it settles
    fast = make(url, server, Clock(at(T21, 0, 11)))

    def finish_fast() -> Any:
        result = fast.collect(T21, T22)
        server.gates[D20].set()
        return result

    results = run(lambda: slow.collect(T20, T21), finish_fast)
    assert not [r for r in results if isinstance(r, Exception)], results
    assert flags(url) == {D20: True, D21: True}
    assert mark(url) < T21  # still inside Dec 20: the unfinished day is discoverable
    assert resume_and_settle(url, server) == T22
    assert flags(url) == {D20: False, D21: False}


def test_a_crashed_earlier_day_stays_discoverable_after_a_later_day_commits(url: str) -> None:
    server = Server({D20: body(D20), D21: body(D21)})
    server.fail = {D20}
    with pytest.raises(CollectorError):
        make(url, server, Clock(at(T21, 1))).collect(T20, T21)  # Dec 20 never stored
    make(url, server, Clock(at(T22, 1))).collect(T21, T22)  # Dec 21 fully settled
    assert mark(url) <= T20 + timedelta(seconds=1)  # resume still at Dec 20
    server.fail = set()
    assert resume_and_settle(url, server) == T22
    assert set(flags(url)) == {D20, D21}


# ---------------------------------------------------------------- reported scenario 2


def test_sequential_collection_crossing_the_settlement_boundary_does_not_skip_a_day(
    url: str,
) -> None:
    server = Server({D20: body(D20), D21: body(D21)})
    clock = Clock(at(T21, 0, 9, 59), at(T21, 0, 10, 1))  # Dec 20 read, then Dec 21 read
    make(url, server, clock).collect(T20, T22)
    assert flags(url) == {D20: True, D21: True}
    assert mark(url) < T21  # not Dec 21 00:00:01
    assert resume_and_settle(url, server) == T22
    assert flags(url) == {D20: False, D21: False}


# ---------------------------------------------------------------- pending and empty days


def test_an_empty_provisional_day_is_remembered_and_settled_later(url: str) -> None:
    server = Server({D20: EMPTY, D21: body(D21)})
    make(url, server, Clock(at(T21, 0, 5), at(T21, 0, 20))).collect(T20, T22)
    assert mark(url) < T21  # Dec 20 has no rows, but it is not settled
    server.bodies[D20] = body(D20, "3.0")  # OpenCost has the data by the next run
    assert resume_and_settle(url, server) == T22
    assert flags(url) == {D20: False, D21: False}


def test_an_empty_settled_day_does_not_hold_the_watermark_back(url: str) -> None:
    server = Server({D20: EMPTY, D21: body(D21)})
    make(url, server, Clock(at(T22, 1))).collect(T20, T22)
    assert mark(url) == T22


def test_a_late_commit_behind_newer_progress_lowers_the_resume_point(url: str) -> None:
    server = Server({D20: body(D20), D21: body(D21)})
    make(url, server, Clock(at(T22, 1))).collect(T21, T22)  # settled through Dec 22
    assert mark(url) == T22
    make(url, server, Clock(at(T21, 0, 9))).collect(T20, T21)  # an older day, still provisional
    assert mark(url) < T21
    assert resume_and_settle(url, server) == T22


def test_a_settled_run_never_regresses_a_settled_watermark(url: str) -> None:
    server = Server({D20: body(D20), D21: body(D21)})
    make(url, server, Clock(at(T22, 1))).collect(T20, T22)
    make(url, server, Clock(at(T22, 2))).collect(T20, T21)  # re-collect an old, settled day
    assert mark(url) == T22


# ---------------------------------------------------------------- several clusters


def test_one_clusters_progress_does_not_hide_another_clusters_unfinished_day(url: str) -> None:
    server = Server({D20: body(D20), D21: body(D21)})
    make(url, server, Clock(at(T21, 0, 5)), "kind-a").collect(T20, T21)  # a: Dec 20 provisional
    make(url, server, Clock(at(T22, 1)), "kind-b").collect(T20, T22)  # b: settled through Dec 22
    assert mark(url) < T21  # the source still resumes at a's unfinished day
    make(url, server, Clock(at(T22, 1)), "kind-a").collect(mark(url), T22)
    assert mark(url) == T22  # now both clusters are settled


def test_the_other_cluster_finishing_first_or_last_gives_the_same_watermark(url: str) -> None:
    server = Server({D20: body(D20), D21: body(D21)})
    make(url, server, Clock(at(T22, 1)), "kind-b").collect(T20, T22)
    make(url, server, Clock(at(T21, 0, 5)), "kind-a").collect(T20, T21)
    assert mark(url) < T21
    make(url, server, Clock(at(T22, 1)), "kind-a").collect(mark(url), T22)
    assert mark(url) == T22


def test_a_cluster_with_nothing_pending_keeps_its_own_state(url: str, connection: Any) -> None:
    server = Server({D20: body(D20)})
    make(url, server, Clock(at(T22, 1)), "kind-a").collect(T20, T21)
    make(url, server, Clock(at(T22, 1)), "kind-b").collect(T20, T21)
    w = read_watermark(connection, Source.OPENCOST)
    assert w is not None and w.last_success_at == T21
    assert set(w.cursor["clusters"]) == {"kind-a", "kind-b"}  # type: ignore[arg-type]


# ---------------------------------------------------------------- invariant under chaos


@pytest.mark.parametrize("seed", range(6))
def test_the_watermark_never_passes_an_unsettled_day_whatever_the_order(
    url: str, seed: int
) -> None:
    """Random requests, clocks, clusters, failures and threads; the invariant must always hold."""
    import random

    rnd = random.Random(seed)
    days = [D20 + timedelta(days=i) for i in range(4)]
    server = Server({d: body(d, str(i + 1)) for i, d in enumerate(days)})
    starts = {d: datetime(d.year, d.month, d.day, tzinfo=UTC) for d in days}

    def job() -> Any:
        first = rnd.randrange(4)
        last = rnd.randrange(first, 4)
        cluster = rnd.choice(["kind-a", "kind-b"])
        clock = at(starts[days[0]], rnd.randrange(0, 96 * 3), rnd.randrange(60))
        server.fail = {rnd.choice(days)} if rnd.random() < 0.2 else set()
        c = make(url, server, Clock(clock), cluster)
        try:
            return c.collect(starts[days[first]], starts[days[last]] + timedelta(days=1))
        except CollectorError:
            return None

    for _ in range(8):
        batch = [job for _ in range(rnd.randint(1, 3))]
        server.fail = set()  # failures are set per job; keep the shared set simple per batch
        run(*batch)
        with db.connect(url) as conn:
            w = read_watermark(conn, Source.OPENCOST)
            unsettled = conn.execute(
                "SELECT min(day) FROM k8s_allocations WHERE provisional"
            ).fetchone()
        if w is not None and unsettled is not None and unsettled[0] is not None:
            begin = datetime(unsettled[0].year, unsettled[0].month, unsettled[0].day, tzinfo=UTC)
            assert w.last_success_at <= begin + timedelta(days=1), (seed, w, unsettled)
            assert w.last_success_at < begin + timedelta(days=1)
    server.fail = set()
    end = T22 + timedelta(days=2)
    for _ in range(3):  # the runner's loop: resume at the watermark, once per cluster
        for cluster in ("kind-a", "kind-b"):
            if _has(url):
                make(url, server, Clock(at(T22, 5 * 24)), cluster).collect(mark(url), end)
    assert not _provisional_left(url)


def _has(url: str) -> bool:
    with db.connect(url) as conn:
        return read_watermark(conn, Source.OPENCOST) is not None


def _provisional_left(url: str) -> bool:
    with db.connect(url) as conn:
        row = conn.execute("SELECT count(*) FROM k8s_allocations WHERE provisional").fetchone()
    return bool(row and row[0])
