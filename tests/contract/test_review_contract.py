"""Contract regression tests for the task 0.1 independent review (BR-REVIEW-NNN)."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import BaseModel

from contract_parsing import markdown_table
from factories import CONTRACTS, REPO_ROOT, contract_text, make_budget
from mlcost import models as m

# --------------------------------------------------------------------------- BR-REVIEW-003

CLAMP_MIN, CLAMP_MAX = Decimal("0.05"), Decimal("20")


def _cell(value: str) -> Decimal | None:
    return None if value == "n/a" else Decimal(value)


def test_003_reconciliation_cases_cover_every_edge() -> None:
    cases = {row[0] for row in markdown_table("metrics.md", "reconciliation-cases")}
    for required in (
        "normal",
        "zero compute, positive bill",
        "zero compute, zero bill",
        "zero compute, negative bill",
        "factor below 0.05",
        "factor above 20",
        "zero bill",
        "negative bill",
    ):
        assert required in cases


def test_003_reconciliation_cases_follow_the_formula_and_conserve() -> None:
    for case, compute, bill, factor, reconciled, residual in markdown_table(
        "metrics.md", "reconciliation-cases"
    ):
        c, b, r = Decimal(compute), Decimal(bill), Decimal(residual)
        f, scaled = _cell(factor), Decimal(reconciled)
        if c == 0:
            assert f is None and scaled == 0 and r == b, case
            continue
        assert f == min(CLAMP_MAX, max(CLAMP_MIN, b / c)), case
        assert scaled == f * c, case
        assert r == b - scaled, case
        assert scaled + r == b, case  # the node bill is allocated exactly once


# --------------------------------------------------------------------------- BR-REVIEW-007


def test_007_money_derived_in_views_uses_half_even_rounding() -> None:
    sql = contract_text("schema.sql")
    assert "CREATE OR REPLACE FUNCTION mlcost_round_half_even" in sql
    assert "CREATE OR REPLACE FUNCTION mlcost_div_round_half_even" in sql
    view = sql.split("CREATE OR REPLACE VIEW v_cost_per_1k_requests", 1)[1].split(";", 1)[0]
    # 0.1C: the quotient is rounded exactly by the helper, never pre-rounded by "/".
    assert "mlcost_div_round_half_even(" in view
    assert "/" not in re.sub(r"--[^\n]*", "", view)
    assert not re.search(r"(?<![_a-z])ROUND\(", view)


# --------------------------------------------------------------------------- BR-REVIEW-009


def _spec() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((CONTRACTS / "openapi.yaml").read_text())
    return loaded


def _validator(schema_name: str) -> Draft202012Validator:
    root = {"$ref": f"#/components/schemas/{schema_name}", "components": _spec()["components"]}
    return Draft202012Validator(root)


WINDOW = m.Window(start=date(2026, 12, 1), end=date(2026, 12, 2))
DISPLAY = m.DisplayInfo(currency="INR", usd_to_display_rate="84")
ROW = m.CostRow(model="churn-predictor", amount_usd="1.5", amount_display="126", source="synthetic")
BUDGET = make_budget()

RESPONSES: dict[str, BaseModel] = {
    "CostsResponse": m.CostsResponse(
        window=WINDOW,
        group_by=["model"],
        display=DISPLAY,
        rows=[ROW, m.CostRow(amount_usd="-2", amount_display="-168")],
        total_usd="1.5",
        shared_usd="0",
        unallocated_usd="0",
        total_rows=2,
        limit=100,
        offset=0,
    ),
    "TimeseriesResponse": m.TimeseriesResponse(
        window=WINDOW,
        step="1d",
        group_by=["team"],
        display=DISPLAY,
        series=[
            m.TimeseriesSeries(
                team="growth",
                points=[m.TimeseriesPoint(day=WINDOW.start, amount_usd="1", amount_display="84")],
            )
        ],
    ),
    "ModelListResponse": m.ModelListResponse(
        display=DISPLAY,
        items=[m.ModelSummary(model="m", team="t", mtd_usd="1", mtd_display="84")],
        total_items=1,
        limit=100,
        offset=0,
    ),
    "ModelDetail": m.ModelDetail(
        model="m",
        window=WINDOW,
        display=DISPLAY,
        total_usd="3",
        total_display="252",
        by_stage=[m.Breakdown(key="train", amount_usd="3", amount_display="252")],
        by_cost_type=[],
        by_experiment=[],
    ),
    "ExperimentListResponse": m.ExperimentListResponse(
        display=DISPLAY,
        items=[
            m.ExperimentCost(
                model="m",
                experiment="e",
                team="t",
                cost_usd="5",
                cost_display="420",
                first_day=WINDOW.start,
                last_day=WINDOW.end,
                run_count=1,
            )
        ],
        total_items=1,
        limit=100,
        offset=0,
    ),
    "BudgetListResponse": m.BudgetListResponse(
        items=[
            m.BudgetStatus(
                budget=BUDGET,
                period_start=date(2026, 12, 1),
                period_end=date(2026, 12, 31),
                spent_usd="10",
                forecast_usd="20",
                pct_spent=4.0,
                pct_forecast=8.0,
                breached_thresholds=[],
            )
        ]
    ),
    "UnallocatedResponse": m.UnallocatedResponse(
        window=WINDOW,
        display=DISPLAY,
        total_usd="10",
        unallocated_usd="2",
        by_reason=[
            m.UnallocatedByReason(reason="missing_label", amount_usd="2", amount_display="168")
        ],
        top_offenders=[
            m.UnallocatedOffender(
                reason="missing_label",
                source="opencost",
                namespace="ml-sandbox",
                resource="job",
                amount_usd="2",
                amount_display="168",
            )
        ],
    ),
    "ReadinessResponse": m.ReadinessResponse(
        status="ready",
        database=True,
        last_engine_run_status="ok",
        last_engine_run_finished_at=datetime(2026, 12, 2, tzinfo=UTC),
    ),
    "HealthResponse": m.HealthResponse(status="ok"),
    "RunTriggerResponse": m.RunTriggerResponse(status="accepted", message="queued"),
    "ErrorResponse": m.ErrorResponse(detail="nope"),
}


@pytest.mark.parametrize("name", sorted(RESPONSES))
def test_009_serialised_responses_validate_against_openapi(name: str) -> None:
    payload = RESPONSES[name].model_dump(mode="json")
    errors = sorted(_validator(name).iter_errors(payload), key=str)
    assert not errors, [f"{list(e.absolute_path)}: {e.message}" for e in errors]


# --------------------------------------------------------------------------- BR-REVIEW-018


def test_018_only_golden_parquet_fixtures_are_unignored() -> None:
    rules = (REPO_ROOT / ".gitignore").read_text().splitlines()
    exceptions = [r for r in rules if r.startswith("!") and r.endswith(".parquet")]
    assert exceptions == ["!tests/golden/**/*.parquet"]
