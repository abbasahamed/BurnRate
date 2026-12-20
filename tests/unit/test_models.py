"""Validation rules of the contract models in mlcost.models."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from factories import (
    make_allocated_cost,
    make_budget,
    make_cost_line_item,
    make_k8s_allocation,
    make_ml_run,
    make_unallocated_detail,
)
from mlcost.models import (
    SHARED_MODEL,
    UNALLOCATED_MODEL,
    CollectResult,
    CostRow,
    CostsResponse,
    CostType,
    DisplayInfo,
    Method,
    SharedPolicy,
    Source,
    Window,
    is_valid_label_value,
)

# --------------------------------------------------------------------------- labels


@pytest.mark.parametrize("value", ["a", "churn-predictor", "x1", "a" * 63, "0-0", "data-prep-v2"])
def test_valid_label_values(value: str) -> None:
    assert is_valid_label_value(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "a" * 64,
        "-leading",
        "trailing-",
        "Upper",
        "under_score",
        "dot.ted",
        "spa ce",
        SHARED_MODEL,
        UNALLOCATED_MODEL,
    ],
)
def test_invalid_label_values(value: str) -> None:
    assert not is_valid_label_value(value)


# --------------------------------------------------------------------------- allocated_costs


def test_direct_row() -> None:
    row = make_allocated_cost()
    assert row.method is Method.DIRECT
    assert row.cost_type is CostType.COMPUTE_CPU


def test_spread_row() -> None:
    row = make_allocated_cost(
        experiment="", stage="serve", cost_type="shared", method="proportional"
    )
    assert row.method is Method.PROPORTIONAL


def test_shared_kept_row() -> None:
    row = make_allocated_cost(
        model=SHARED_MODEL,
        experiment="",
        team="",
        stage="",
        env="",
        method="none",
        cost_type="other",
        source="synthetic",
    )
    assert row.model == SHARED_MODEL


def test_unallocated_row() -> None:
    row = make_allocated_cost(
        model=UNALLOCATED_MODEL,
        experiment="",
        team="",
        stage="",
        env="",
        method="none",
        reason="missing_label",
    )
    assert row.reason == "missing_label"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"model": UNALLOCATED_MODEL, "method": "none"}, "need method 'none' and a reason"),
        ({"model": UNALLOCATED_MODEL, "reason": "missing_label"}, "need method 'none'"),
        ({"model": SHARED_MODEL, "method": "even"}, "need method 'none'"),
        ({"reason": "missing_label"}, "direct rows must not carry a reason"),
        ({"method": "proportional"}, "spread rows need"),  # cost_type is not shared
        ({"method": "even", "cost_type": "shared"}, "spread rows need"),  # has experiment
        ({"method": "none"}, "can never have method 'none'"),
        ({"model": "Churn"}, "neither a valid label value nor a reserved model"),
        ({"model": "__other__"}, "neither a valid label value nor a reserved model"),
        ({"experiment": "Bad_Exp"}, "label value pattern"),
        ({"team": "growth team"}, "label value pattern"),
        ({"stage": "training"}, "is not one of"),
        ({"env": "production"}, "is not one of"),
        ({"source": "mlflow"}, "cannot be an allocation source"),
        ({"cost_type": "gpu"}, "Input should be"),
        ({"extra_field": 1}, "Extra inputs are not permitted"),
    ],
)
def test_invalid_allocated_rows(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_allocated_cost(**overrides)


def test_empty_dimensions_are_allowed() -> None:
    row = make_allocated_cost(experiment="", team="", stage="", env="")
    assert (row.experiment, row.team, row.stage, row.env) == ("", "", "", "")


def test_shared_policies_are_a_subset_of_methods() -> None:
    assert {p.value for p in SharedPolicy} <= {m.value for m in Method}


# --------------------------------------------------------------------------- cost_line_items


def test_line_item_timestamps_are_normalised_to_utc() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    item = make_cost_line_item(
        charge_period_start=datetime(2026, 12, 1, 5, 30, tzinfo=ist),
        charge_period_end=datetime(2026, 12, 1, 6, 30, tzinfo=ist),
    )
    assert item.charge_period_start == datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    assert item.charge_period_start.utcoffset() == timedelta(0)


def test_line_item_rejects_naive_timestamps() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        make_cost_line_item(charge_period_start=datetime(2026, 12, 1))  # noqa: DTZ001


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"tags": {"user:ml-model": "churn-predictor"}}, "not normalised"),
        ({"tags": {"ML-Model": "churn-predictor"}}, "not normalised"),
        (
            {
                "charge_period_start": datetime(2026, 12, 1, 2, tzinfo=UTC),
                "charge_period_end": datetime(2026, 12, 1, 1, tzinfo=UTC),
            },
            "must be after charge_period_start",
        ),
        ({"billing_currency": "usd"}, "String should match pattern"),
        ({"row_hash": "not-a-hash"}, "String should match pattern"),
        ({"source": "opencost"}, "is not a billing source"),
        ({"charge_category": "usage"}, "Input should be"),
        ({"provider": ""}, "at least 1 character"),
    ],
)
def test_invalid_line_items(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_cost_line_item(**overrides)


def test_line_item_accepts_normalised_tags_and_credits() -> None:
    item = make_cost_line_item(
        charge_category="Credit",
        billed_cost="-1.5",
        effective_cost="-1.5",
        tags={"ml-model": "churn-predictor", "aws:createdby": "x"},
    )
    assert item.billed_cost == Decimal("-1.500000")
    assert item.tags["ml-model"] == "churn-predictor"


# --------------------------------------------------------------------------- k8s_allocations


def test_component_cost_excludes_openCost_total() -> None:
    alloc = make_k8s_allocation(
        cpu_cost="1",
        gpu_cost="2",
        ram_cost="0.5",
        pv_cost="0.25",
        network_cost="0.125",
        lb_cost="0.125",
        total_cost="999",
    )
    assert alloc.component_cost == Decimal("4.000000")


def test_ram_byte_hours_keep_two_places() -> None:
    assert make_k8s_allocation(ram_byte_hours="1073741824.25").ram_byte_hours > 0
    with pytest.raises(ValidationError, match="more than 2 decimal places"):
        make_k8s_allocation(ram_byte_hours="1.255")


def test_idle_rows_are_plain_pods_named_idle() -> None:
    assert make_k8s_allocation(pod="__idle__", namespace="__idle__").pod == "__idle__"


# --------------------------------------------------------------------------- budgets


def test_budget_defaults_and_normalisation() -> None:
    budget = make_budget(thresholds=[100, 50, 80, 50])
    assert budget.thresholds == [50, 80, 100]
    assert budget.period == "monthly"
    assert make_budget().thresholds == [50, 80, 100]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"scope_type": "total", "scope_value": "everything"}, "scope_value 'all'"),
        ({"scope_value": "Growth"}, "not a valid label value"),
        ({"thresholds": []}, "at least 1 item"),
        ({"thresholds": [0]}, "greater than or equal to 1"),
        ({"thresholds": [1001]}, "less than or equal to 1000"),
        ({"channels": ["pager"]}, "Input should be"),
        ({"period": "weekly"}, "Input should be 'monthly'"),
        ({"id": "Growth Team"}, "String should match pattern"),
    ],
)
def test_invalid_budgets(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_budget(**overrides)


def test_total_budget() -> None:
    assert make_budget(id="total", scope_type="total", scope_value="all").scope_value == "all"


# --------------------------------------------------------------------------- misc models


def test_ml_run_times_must_be_aware() -> None:
    assert make_ml_run(start_time=datetime(2026, 12, 1, tzinfo=UTC)).start_time is not None
    with pytest.raises(ValidationError):
        make_ml_run(start_time=datetime(2026, 12, 1))  # noqa: DTZ001


def test_unallocated_detail_requires_reason_and_allocation_source() -> None:
    assert make_unallocated_detail().reason == "missing_label"
    with pytest.raises(ValidationError):
        make_unallocated_detail(reason="")
    with pytest.raises(ValidationError):
        make_unallocated_detail(source="prom_usage")


def test_collect_result() -> None:
    result = CollectResult(
        source=Source.OPENCOST, rows_written=3, days_touched=frozenset({date(2026, 12, 1)})
    )
    assert date(2026, 12, 1) in result.days_touched
    with pytest.raises(ValidationError):
        CollectResult(source=Source.OPENCOST, rows_written=-1)


def test_costs_response_serialises_money_as_strings() -> None:
    response = CostsResponse(
        window=Window(start=date(2026, 12, 1), end=date(2026, 12, 7)),
        group_by=["model", "stage"],
        display=DisplayInfo(currency="INR", usd_to_display_rate="84"),
        rows=[
            CostRow(
                model="churn-predictor",
                stage="train",
                amount_usd="10",
                amount_display=Decimal("840.00"),
            ),
        ],
        total_usd="10",
        shared_usd="0",
        unallocated_usd="0",
        total_rows=1,
        limit=100,
        offset=0,
    )
    payload = response.model_dump(mode="json")
    assert payload["total_usd"] == "10.000000"
    assert payload["rows"][0]["amount_display"] == "840.00"
    assert payload["display"]["usd_to_display_rate"] == "84.000000"
    assert payload["rows"][0]["team"] is None
