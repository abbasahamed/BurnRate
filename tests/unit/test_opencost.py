"""OpenCost collector: parsing real fixtures, HTTP behaviour and the UTC-day helpers."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from mlcost.collectors import opencost
from mlcost.collectors.base import UpstreamError, require_utc, utc_days
from mlcost.collectors.opencost import (
    OpenCostCollector,
    canonical_label_key,
    canonical_labels,
    fetch_allocations,
    merge_duplicates,
    normalise_provider_id,
    parse_allocation_response,
    window_for,
)
from mlcost.models import IDLE_POD, K8sAllocation

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "opencost"
BASE = "http://opencost.test:9003"
DAY = date(2026, 12, 20)
NOON = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
NEXT_DAY = datetime(2026, 12, 22, 3, 0, tzinfo=UTC)


def raw(name: str) -> Any:
    """The fixture exactly as the collector parses it: floats read as Decimal."""
    text = (FIXTURES / name).read_text()
    return json.loads(text, parse_float=Decimal)


def pod_rows(provisional: bool = True) -> list[K8sAllocation]:
    return parse_allocation_response(
        raw("allocation_2026-12-20_pod.json"), DAY, "kind-mlcost", provisional
    )


def alloc(name: str, **fields: Any) -> dict[str, Any]:
    properties = {"namespace": "ml-train", "pod": name, "node": "n1", "cluster": "x"}
    properties |= fields.pop("properties", {})
    return {
        "name": name,
        "properties": properties,
        "window": {"start": "2026-12-20T00:00:00Z", "end": "2026-12-21T00:00:00Z"},
        **fields,
    }


def body(**allocations: Any) -> dict[str, Any]:
    return {"code": 200, "data": [allocations]}


# ------------------------------------------------------------------ real fixtures


def test_pod_fixture_parses_every_allocation() -> None:
    rows = pod_rows()
    assert len(rows) == len(raw("allocation_2026-12-20_pod.json")["data"][0]) == 53
    assert {r.cluster for r in rows} == {"kind-mlcost"}
    assert {r.day for r in rows} == {DAY}
    assert all(r.provisional for r in rows)
    assert len({(r.namespace, r.pod, r.node) for r in rows}) == len(rows)


def test_idle_row_has_the_contract_identity() -> None:
    (idle,) = [r for r in pod_rows() if r.pod == IDLE_POD]
    assert (idle.namespace, idle.node, idle.provider_id) == ("__idle__", "", None)
    # The fixture records the live OpenCost: one cluster-level idle row, no node.
    source = raw("allocation_2026-12-20_pod.json")["data"][0]["__idle__"]
    assert "node" not in source["properties"]
    assert idle.cpu_cost == opencost.to_money(source["cpuCost"]) > 0


def test_costs_are_decimal_exact_not_float_noise() -> None:
    source = raw("allocation_2026-12-20_pod.json")["data"][0]
    by_pod = {r.pod: r for r in pod_rows()}
    tiny = by_pod["mlflow-unmounted-pvcs"]
    assert source["mlflow/mlflow-unmounted-pvcs"]["pvCost"] == Decimal("0.00003")
    assert tiny.pv_cost == Decimal("0.000030")
    for name, allocation in source.items():
        row = by_pod[allocation["properties"].get("pod", "__idle__")]
        assert isinstance(row.cpu_cost, Decimal)
        assert row.cpu_cost == opencost.to_money(allocation["cpuCost"]), name
        assert row.ram_byte_hours == Decimal(allocation["ramByteHours"]).quantize(Decimal("0.01"))


def test_labels_are_mapped_back_to_contract_keys() -> None:
    serving = [r for r in pod_rows() if r.namespace == "ml-serve" and r.pod != IDLE_POD]
    assert len(serving) >= 3
    for row in serving:
        assert {"ml-model", "ml-team", "ml-stage"} <= set(row.labels)
        assert "ml_model" not in row.labels
    assert {"churn-predictor", "fraud-detector", "reco-ranker"} <= {
        r.labels["ml-model"] for r in serving
    }
    # keys that are not contract keys stay exactly as OpenCost sanitised them
    assert "app_kubernetes_io_name" in serving[0].labels


def test_node_identity_and_provider_id_normalisation() -> None:
    rows = [r for r in pod_rows() if r.pod != IDLE_POD and r.node]
    assert {r.node for r in rows} == {"mlcost-worker", "mlcost-worker2", "mlcost-control-plane"}
    assert {r.provider_id for r in rows} == {f"kind://{n}" for n in {r.node for r in rows}}
    raw_ids = {
        a["properties"]["providerID"]
        for a in raw("allocation_2026-12-20_pod.json")["data"][0].values()
        if a["properties"].get("providerID")
    }
    assert all(i.startswith("kind://docker/mlcost/") for i in raw_ids)


def test_unmounted_pvc_rows_keep_their_namespace_and_have_no_node() -> None:
    rows = {r.pod: r for r in pod_rows() if "unmounted" in r.pod}
    assert rows["mlflow-unmounted-pvcs"].namespace == "mlflow"
    assert rows["mlflow-unmounted-pvcs"].node == ""


def test_pod_fixture_agrees_with_the_model_level_fixture() -> None:
    """Model-level OpenCost totals (captured seconds later) match the sum of parsed pod rows."""
    model = raw("allocation_2026-12-20_model.json")["data"][0]
    labelled: dict[str, Decimal] = {}
    for row in pod_rows():
        if "ml-model" in row.labels:
            labelled[row.labels["ml-model"]] = (
                labelled.get(row.labels["ml-model"], Decimal(0)) + row.component_cost
            )
    for name in ("churn-predictor", "fraud-detector", "reco-ranker"):
        assert abs(labelled[name] - opencost.to_money(model[name]["totalCost"])) < Decimal("0.001")


def test_every_dollar_of_the_fixture_is_kept() -> None:
    source = raw("allocation_2026-12-20_pod.json")["data"][0]
    total = sum((opencost.to_money(a["totalCost"]) for a in source.values()), Decimal(0))
    assert sum((r.total_cost for r in pod_rows()), Decimal(0)) == total


def test_empty_day_fixture_gives_no_rows() -> None:
    text = (FIXTURES / "allocation_empty_day.json").read_text()
    assert parse_allocation_response(json.loads(text), date(2026, 12, 19), "c", False) == []


def test_node_fixture_documents_provider_ids() -> None:
    nodes = raw("allocation_2026-12-20_node.json")["data"][0]
    ids = {
        a["properties"].get("providerID") for a in nodes.values() if "providerID" in a["properties"]
    }
    assert {normalise_provider_id(i) for i in ids} == {
        "kind://mlcost-control-plane",
        "kind://mlcost-worker",
        "kind://mlcost-worker2",
    }


# ------------------------------------------------------------------ labels and ids


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("ml_model", "ml-model"),
        ("label_ml_model", "ml-model"),
        ("ml-model", "ml-model"),
        ("ML_MODEL", "ml-model"),
        ("label_ml_run_id", "ml-run-id"),
        ("ml_env", "ml-env"),
        ("app_kubernetes_io_name", "app_kubernetes_io_name"),
        ("label_other", "label_other"),
        ("ml_modelx", "ml_modelx"),
    ],
)
def test_canonical_label_key(key: str, expected: str) -> None:
    assert canonical_label_key(key) == expected


def test_label_collision_is_deterministic() -> None:
    labels = {"label_ml_model": "c", "ml_model": "b", "ml-model": "a"}
    assert canonical_labels(labels)["ml-model"] == "a"
    assert canonical_labels({"label_ml_model": "c", "ml_model": "b"})["ml-model"] == "b"
    assert canonical_labels(None) == {}
    assert canonical_labels({"ml_team": None}) == {}


def test_labels_must_be_an_object() -> None:
    with pytest.raises(UpstreamError):
        canonical_labels(["ml_model"])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("kind://docker/mlcost/mlcost-worker", "kind://mlcost-worker"),
        ("kind://mlcost-worker", "kind://mlcost-worker"),
        ("aws:///us-east-1a/i-0abc", "aws:///us-east-1a/i-0abc"),
        ("gce://proj/us-central1-a/gke-node", "gce://proj/us-central1-a/gke-node"),
        ("  aws:///us-east-1a/i-0abc ", "aws:///us-east-1a/i-0abc"),
        ("", None),
        ("   ", None),
        (None, None),
        (7, None),
    ],
)
def test_normalise_provider_id(value: object, expected: str | None) -> None:
    assert normalise_provider_id(value) == expected


# ------------------------------------------------------------------ parsing rules


def test_idle_per_node_rows_stay_separate() -> None:
    data = body(
        **{
            "n1/__idle__": alloc("__idle__", properties={"namespace": None, "pod": None}),
            "n2/__idle__": alloc("__idle__", properties={"node": "n2", "namespace": None}),
        }
    )
    rows = parse_allocation_response(data, DAY, "c", False)
    assert sorted((r.pod, r.node) for r in rows) == [("__idle__", "n1"), ("__idle__", "n2")]
    assert {r.namespace for r in rows} == {"__idle__"}


def test_namespace_and_pod_come_from_the_key_when_properties_lack_them() -> None:
    data = body(**{"ml-train/job-1": {"properties": {"cluster": "x"}, "cpuCost": Decimal("1.5")}})
    (row,) = parse_allocation_response(data, DAY, "c", False)
    assert (row.namespace, row.pod, row.cpu_cost) == ("ml-train", "job-1", Decimal("1.500000"))


def test_allocation_without_namespace_or_pod_is_an_error() -> None:
    with pytest.raises(UpstreamError, match="no namespace and pod"):
        parse_allocation_response(body(lone={"properties": {}}), DAY, "c", False)


def test_money_is_rounded_half_even_once() -> None:
    data = body(a=alloc("a", cpuCost=Decimal("0.0000005"), ramCost=Decimal("0.0000015")))
    (row,) = parse_allocation_response(data, DAY, "c", False)
    assert (row.cpu_cost, row.ram_cost) == (Decimal("0.000000"), Decimal("0.000002"))


def test_negative_cost_is_preserved() -> None:
    (row,) = parse_allocation_response(body(a=alloc("a", cpuCost=Decimal("-0.25"))), DAY, "c", 0)
    assert row.cpu_cost == Decimal("-0.250000")


def test_missing_cost_fields_default_to_zero() -> None:
    (row,) = parse_allocation_response(body(a=alloc("a")), DAY, "c", False)
    assert row.component_cost == row.total_cost == 0


@pytest.mark.parametrize("bad", ["1.5", True, [1], {"a": 1}])
def test_non_numeric_cost_is_rejected(bad: object) -> None:
    with pytest.raises(UpstreamError, match="not a number"):
        parse_allocation_response(body(a=alloc("a", cpuCost=bad)), DAY, "c", False)


def test_huge_cost_is_rejected_not_truncated() -> None:
    with pytest.raises(UpstreamError):
        parse_allocation_response(body(a=alloc("a", cpuCost=Decimal("1e20"))), DAY, "c", False)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"code": 500, "message": "boom"},
        {"code": 200, "data": "x"},
        {"code": 200, "data": [{}, {}]},
        {"code": 200, "data": [[]]},
    ],
)
def test_malformed_bodies_fail_loudly(payload: object) -> None:
    with pytest.raises(UpstreamError):
        parse_allocation_response(payload, DAY, "c", False)


def test_null_and_empty_data_mean_an_empty_day() -> None:
    for data in (None, [], [{}]):
        assert parse_allocation_response({"code": 200, "data": data}, DAY, "c", False) == []


def test_window_mismatch_is_an_error() -> None:
    wrong = alloc("a")
    wrong["window"] = {"start": "2026-12-19T00:00:00Z", "end": "2026-12-20T00:00:00Z"}
    with pytest.raises(UpstreamError, match="expected 2026-12-20T00:00:00Z"):
        parse_allocation_response(body(a=wrong), DAY, "c", False)
    wrong["window"] = {"start": "garbage"}
    with pytest.raises(UpstreamError, match="bad window"):
        parse_allocation_response(body(a=wrong), DAY, "c", False)


def test_duplicate_identities_are_summed_not_dropped() -> None:
    first = parse_allocation_response(body(a=alloc("p", cpuCost=Decimal("1"))), DAY, "c", False)
    second = parse_allocation_response(body(a=alloc("p", cpuCost=Decimal("2"))), DAY, "c", False)
    (merged,) = merge_duplicates([*first, *second])
    assert merged.cpu_cost == Decimal("3")


# ------------------------------------------------------------------ HTTP


def ok_body() -> dict[str, Any]:
    return json.loads((FIXTURES / "allocation_2026-12-20_pod.json").read_text())


def test_window_for_is_a_utc_day() -> None:
    assert window_for(DAY) == "2026-12-20T00:00:00Z,2026-12-21T00:00:00Z"


@respx.mock
def test_request_parameters_and_provisional_flag() -> None:
    route = respx.get(f"{BASE}/allocation").mock(return_value=httpx.Response(200, json=ok_body()))
    rows = fetch_allocations(BASE + "/", DAY, "kind-mlcost", clock=lambda: NOON)
    assert len(rows) == 53 and all(r.provisional for r in rows)
    params = dict(route.calls.last.request.url.params)
    assert params == {
        "window": "2026-12-20T00:00:00Z,2026-12-21T00:00:00Z",
        "aggregate": "namespace,pod",
        "accumulate": "true",
        "includeIdle": "true",
        "idleByNode": "true",
    }


@respx.mock
def test_a_fetch_just_after_midnight_is_still_provisional() -> None:
    # OpenCost's last 5-minute sample of the day may not exist yet: settle for 10 minutes
    respx.get(f"{BASE}/allocation").mock(return_value=httpx.Response(200, json=ok_body()))
    rows = fetch_allocations(BASE, DAY, "k", clock=lambda: datetime(2026, 12, 21, 0, 9, tzinfo=UTC))
    assert all(r.provisional for r in rows)


@respx.mock
def test_a_finished_day_is_not_provisional() -> None:
    respx.get(f"{BASE}/allocation").mock(return_value=httpx.Response(200, json=ok_body()))
    rows = fetch_allocations(
        BASE, DAY, "k", clock=lambda: datetime(2026, 12, 21, 0, 10, tzinfo=UTC)
    )
    assert not any(r.provisional for r in rows)


@respx.mock
def test_retries_5xx_with_exponential_backoff_then_succeeds() -> None:
    route = respx.get(f"{BASE}/allocation").mock(
        side_effect=[httpx.Response(503), httpx.Response(502), httpx.Response(200, json=ok_body())]
    )
    sleeps: list[float] = []
    rows = fetch_allocations(BASE, DAY, "k", sleep=sleeps.append, backoff_s=0.5)
    assert len(rows) == 53 and route.call_count == 3
    assert sleeps == [0.5, 1.0]


@respx.mock
def test_gives_up_after_bounded_retries() -> None:
    route = respx.get(f"{BASE}/allocation").mock(return_value=httpx.Response(500, text="down"))
    sleeps: list[float] = []
    with pytest.raises(UpstreamError, match="HTTP 500 after 4 attempt"):
        fetch_allocations(BASE, DAY, "k", retries=3, sleep=sleeps.append)
    assert route.call_count == 4 and len(sleeps) == 3


@respx.mock
def test_connection_errors_and_timeouts_are_retried_then_reported() -> None:
    route = respx.get(f"{BASE}/allocation").mock(
        side_effect=[
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("slow"),
            httpx.ConnectError("x"),
        ]
    )
    with pytest.raises(UpstreamError, match="unreachable.*ConnectError"):
        fetch_allocations(BASE, DAY, "k", retries=2, sleep=lambda _s: None)
    assert route.call_count == 3


@respx.mock
def test_client_errors_are_not_retried() -> None:
    route = respx.get(f"{BASE}/allocation").mock(return_value=httpx.Response(400, text="bad"))
    with pytest.raises(UpstreamError, match="HTTP 400"):
        fetch_allocations(BASE, DAY, "k", sleep=lambda _s: pytest.fail("must not sleep"))
    assert route.call_count == 1


@respx.mock
def test_opencost_not_ready_is_a_clear_error() -> None:
    respx.get(f"{BASE}/allocation").mock(
        return_value=httpx.Response(200, json={"code": 503, "message": "warming up"})
    )
    with pytest.raises(UpstreamError, match="code 503: warming up"):
        fetch_allocations(BASE, DAY, "k")


@pytest.mark.parametrize("text", ["<html>", '{"code": 200, "data": [{"a": NaN}]}', ""])
@respx.mock
def test_invalid_json_is_an_upstream_error(text: str) -> None:
    respx.get(f"{BASE}/allocation").mock(return_value=httpx.Response(200, text=text))
    with pytest.raises(UpstreamError, match="invalid JSON"):
        fetch_allocations(BASE, DAY, "k")


@respx.mock
def test_caller_supplied_client_is_left_open() -> None:
    respx.get(f"{BASE}/allocation").mock(return_value=httpx.Response(200, json=ok_body()))
    with httpx.Client() as client:
        fetch_allocations(BASE, DAY, "k", client=client)
        assert not client.is_closed


# ------------------------------------------------------------------ UTC days


def test_utc_days_covers_partial_and_exact_boundaries() -> None:
    d = datetime
    assert utc_days(d(2026, 12, 1, 5, tzinfo=UTC), d(2026, 12, 1, 6, tzinfo=UTC)) == [
        date(2026, 12, 1)
    ]
    assert utc_days(d(2026, 12, 1, tzinfo=UTC), d(2026, 12, 3, tzinfo=UTC)) == [
        date(2026, 12, 1),
        date(2026, 12, 2),
    ]
    assert utc_days(d(2026, 12, 1, 23, 59, tzinfo=UTC), d(2026, 12, 2, 0, 1, tzinfo=UTC)) == [
        date(2026, 12, 1),
        date(2026, 12, 2),
    ]
    assert utc_days(d(2026, 12, 2, tzinfo=UTC), d(2026, 12, 2, tzinfo=UTC)) == []
    assert utc_days(d(2026, 12, 3, tzinfo=UTC), d(2026, 12, 2, tzinfo=UTC)) == []


def test_utc_days_uses_utc_not_local_time() -> None:
    from datetime import timedelta, timezone

    tz = timezone(timedelta(hours=-5))
    # 20:00 on Dec 1 in UTC-5 is 01:00 on Dec 2 UTC
    assert utc_days(datetime(2026, 12, 1, 20, tzinfo=tz), datetime(2026, 12, 1, 21, tzinfo=tz)) == [
        date(2026, 12, 2)
    ]


def test_naive_datetimes_are_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        require_utc(datetime(2026, 12, 1), "since")  # noqa: DTZ001
    with pytest.raises(ValueError, match="until"):
        utc_days(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2))  # noqa: DTZ001


def test_an_empty_range_does_not_touch_the_database_or_network() -> None:
    collector = OpenCostCollector(BASE, "kind-mlcost", "postgresql://nobody@127.0.0.1:1/none")
    result = collector.collect(NOON, NOON)
    assert (result.rows_written, result.days_touched, result.provisional_days) == (
        0,
        frozenset(),
        frozenset(),
    )
    assert result.source.value == "opencost"


# ------------------------------------------------------------------ windows and reconciliation


def _with_window(win_start: str, win_end: str | None, **fields: Any) -> dict[str, Any]:
    allocation = alloc("a", **fields)
    allocation["window"] = {"start": win_start} | ({"end": win_end} if win_end else {})
    return body(a=allocation)


@pytest.mark.parametrize(
    "end",
    ["2026-12-22T00:00:00Z", "2026-12-20T12:00:00Z", "2026-12-19T00:00:00Z", "nonsense"],
)
def test_the_enclosing_window_must_be_exactly_the_requested_day(end: str) -> None:
    with pytest.raises(UpstreamError, match="window"):
        parse_allocation_response(_with_window("2026-12-20T00:00:00Z", end), DAY, "c", False)


def test_lifetime_and_window_are_validated_separately() -> None:
    day_end = "2026-12-21T00:00:00Z"
    ok = _with_window(
        "2026-12-20T00:00:00Z", day_end, start="2026-12-20T03:00:00Z", end="2026-12-20T04:00:00Z"
    )
    assert len(parse_allocation_response(ok, DAY, "c", False)) == 1
    for start, end in [
        ("2026-12-19T23:00:00Z", "2026-12-20T04:00:00Z"),  # starts before the day
        ("2026-12-20T03:00:00Z", "2026-12-21T00:00:01Z"),  # ends after the window
        ("2026-12-20T05:00:00Z", "2026-12-20T04:00:00Z"),  # runs backwards
    ]:
        bad = _with_window("2026-12-20T00:00:00Z", day_end, start=start, end=end)
        with pytest.raises(UpstreamError, match="lifetime"):
            parse_allocation_response(bad, DAY, "c", False)


def test_all_seven_fixture_sums_match_an_independent_decimal_parse() -> None:
    source = raw("allocation_2026-12-20_pod.json")["data"][0]
    columns = {
        "cpu_cost": "cpuCost",
        "gpu_cost": "gpuCost",
        "ram_cost": "ramCost",
        "pv_cost": "pvCost",
        "network_cost": "networkCost",
        "lb_cost": "loadBalancerCost",
        "total_cost": "totalCost",
    }
    rows = pod_rows()
    for field, key in columns.items():
        expected = sum((opencost.to_money(a[key]) for a in source.values()), Decimal(0))
        assert sum((getattr(r, field) for r in rows), Decimal(0)) == expected, field
    components = sum((r.component_cost for r in rows), Decimal(0))
    assert components == sum(
        (
            sum(opencost.to_money(a[k]) for k in list(columns.values())[:-1])
            for a in source.values()
        ),
        Decimal(0),
    )


# ------------------------------------------------------------------ history guard (pure rules)


def _rows(*specs: tuple[str, str, str]) -> list[Any]:
    return [
        opencost.K8sAllocation(
            day=DAY, cluster="k", namespace="ns", pod=p, cpu_core_hours=Decimal(c),
            ram_byte_hours=Decimal(r), cpu_cost=Decimal("1"),
        )
        for p, c, r in specs
    ]  # fmt: skip


def _shrink(stored: list[Any], new: list[Any], tol: str = "0.05") -> str | None:
    cov = opencost.coverage_of(stored)
    pods = {(r.namespace, r.pod) for r in stored if r.pod != opencost.IDLE_POD}
    return opencost.assess_shrink(cov, pods, new, Decimal(tol))


def test_hours_and_pods_decide_not_money() -> None:
    stored = _rows(("a", "24", "100"), ("b", "24", "100"))
    cheaper = [r.model_copy(update={"cpu_cost": Decimal("0.01")}) for r in stored]
    assert _shrink(stored, cheaper) is None  # a price correction is not data loss
    assert _shrink(stored, _rows(("a", "24", "100"), ("b", "24", "100"), ("c", "1", "1"))) is None


def test_the_tolerance_boundary_is_inclusive_of_exactly_five_percent() -> None:
    stored = _rows(("a", "100", "100"))
    assert _shrink(stored, _rows(("a", "95", "100"))) is None  # exactly -5 %
    assert "cpu core-hours" in (_shrink(stored, _rows(("a", "94.9", "100"))) or "")


def test_missing_pods_are_flagged_idle_rows_never_count() -> None:
    stored = _rows(("a", "10", "10"), ("b", "10", "10"), ("c", "10", "10"), ("d", "10", "10"))
    assert "1 of 4 stored pods" in (_shrink(stored, stored[:3]) or "")
    idle = [*stored, *_rows((opencost.IDLE_POD, "99", "99"))]
    assert _shrink(idle, stored) is None  # losing the idle row is not lost pod history
    assert _shrink([], stored) is None  # nothing stored, nothing to lose
