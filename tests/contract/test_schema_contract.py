"""contracts/schema.sql and mlcost.models describe the same tables, types and enums."""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from contract_parsing import schema_in_checks, schema_regex_literals, schema_tables, schema_views
from factories import (
    contract_text,
    make_allocated_cost,
    make_budget,
    make_cost_line_item,
    make_engine_run,
    make_k8s_allocation,
    make_unallocated_detail,
)
from mlcost import models as m

# Table -> (model, columns that exist only in the database)
TABLE_MODELS: dict[str, tuple[type[BaseModel], set[str]]] = {
    "ingest_watermarks": (m.IngestWatermark, set()),
    "k8s_allocations": (m.K8sAllocation, {"ingested_at"}),
    "cost_line_items": (m.CostLineItem, {"id", "ingested_at"}),
    "ml_runs": (m.MLRun, set()),
    "model_usage": (m.ModelUsage, set()),
    "engine_runs": (m.EngineRun, set()),
    "allocated_costs": (m.AllocatedCost, set()),
    "unallocated_details": (m.UnallocatedDetail, set()),
    "budgets": (m.Budget, set()),
}
BOOKKEEPING_TABLES = {"schema_meta"}

REQUIRED_VIEWS = {
    "v_daily_by_model",
    "v_mtd_by_model",
    "v_experiment_cost",
    "v_cost_per_1k_requests",
    "v_budget_status",
    "v_unallocated_share",
}

# Each IN-list CHECK constraint -> the Python values it must equal.
CHECK_VALUES: dict[str, set[str]] = {
    "ingest_watermarks_source_chk": {s.value for s in m.Source},
    "cost_line_items_source_chk": {s.value for s in m.BILLING_SOURCES},
    "cost_line_items_charge_category_chk": {c.value for c in m.ChargeCategory},
    "engine_runs_status_chk": {s.value for s in m.EngineRunStatus},
    "allocated_costs_stage_chk": {"", *m.STAGES},
    "allocated_costs_env_chk": {"", *m.ENVS},
    "allocated_costs_cost_type_chk": {c.value for c in m.CostType},
    "allocated_costs_source_chk": {s.value for s in m.ALLOCATION_SOURCES},
    "allocated_costs_method_chk": {x.value for x in m.Method},
    "unallocated_details_source_chk": {s.value for s in m.ALLOCATION_SOURCES},
    "budgets_scope_type_chk": {s.value for s in m.ScopeType},
    "budgets_period_chk": {"monthly"},
}


def test_every_table_has_a_model_or_is_bookkeeping() -> None:
    assert set(schema_tables()) == set(TABLE_MODELS) | BOOKKEEPING_TABLES


@pytest.mark.parametrize("table", sorted(TABLE_MODELS))
def test_model_fields_equal_table_columns(table: str) -> None:
    model, db_only = TABLE_MODELS[table]
    columns = {c.name for c in schema_tables()[table]}
    assert set(model.model_fields) == columns - db_only


def test_all_six_views_are_defined() -> None:
    assert set(schema_views()) == REQUIRED_VIEWS


def _sql_without_comments() -> str:
    return re.sub(r"--[^\n]*", "", contract_text("schema.sql"))


def test_no_floating_point_types_anywhere() -> None:
    sql = _sql_without_comments().upper()
    for forbidden in ("REAL", "DOUBLE PRECISION", "FLOAT", "FLOAT4", "FLOAT8"):
        assert not re.search(rf"\b{forbidden}\b", sql), f"{forbidden} found in schema.sql"


def test_no_timestamps_without_time_zone() -> None:
    sql = contract_text("schema.sql")
    assert not re.search(r"\bTIMESTAMP\b", sql), "use TIMESTAMPTZ, never TIMESTAMP"
    types = {c.sql_type for cols in schema_tables().values() for c in cols}
    assert "TIMESTAMPTZ" in types


def test_money_columns_are_numeric() -> None:
    for table, columns in schema_tables().items():
        for col in columns:
            if col.name.endswith(("_cost", "_usd")):
                expected = "NUMERIC(18,2)" if table == "budgets" else "NUMERIC(18,6)"
                assert col.sql_type == expected, f"{table}.{col.name} is {col.sql_type}"


MONEY_FACTORIES: list[tuple[Callable[..., BaseModel], str]] = [
    *[
        (make_k8s_allocation, f)
        for f in ("cpu_cost", "gpu_cost", "ram_cost", "pv_cost", "network_cost", "lb_cost")
    ],
    (make_k8s_allocation, "total_cost"),
    (make_cost_line_item, "billed_cost"),
    (make_cost_line_item, "effective_cost"),
    (make_cost_line_item, "list_cost"),
    (make_allocated_cost, "amount_usd"),
    (make_unallocated_detail, "amount_usd"),
    (make_engine_run, "total_billed_usd"),
    (make_engine_run, "total_allocated_usd"),
    (make_engine_run, "max_day_drift_usd"),
]


@pytest.mark.parametrize(("factory", "field"), MONEY_FACTORIES)
def test_money_fields_enforce_the_column_scale(
    factory: Callable[..., BaseModel], field: str
) -> None:
    built: Any = factory(**{field: "1.000001"})
    assert getattr(built, field) == Decimal("1.000001")
    with pytest.raises(ValidationError):
        factory(**{field: "1.0000001"})


def test_every_money_column_is_covered_by_a_scale_test() -> None:
    covered = {(f.__name__, field) for f, field in MONEY_FACTORIES}
    model_to_factory = {
        "k8s_allocations": "make_k8s_allocation",
        "cost_line_items": "make_cost_line_item",
        "allocated_costs": "make_allocated_cost",
        "unallocated_details": "make_unallocated_detail",
        "engine_runs": "make_engine_run",
    }
    for table, columns in schema_tables().items():
        for col in columns:
            if col.sql_type == "NUMERIC(18,6)" and col.name.endswith(("_cost", "_usd")):
                assert (model_to_factory[table], col.name) in covered, f"{table}.{col.name}"


def test_budget_amount_scale() -> None:
    assert make_budget(amount_usd="1.01").amount_usd == Decimal("1.01")
    with pytest.raises(ValidationError):
        make_budget(amount_usd="1.001")


@pytest.mark.parametrize("constraint", sorted(CHECK_VALUES))
def test_check_constraint_values_equal_python_enums(constraint: str) -> None:
    checks = schema_in_checks()
    assert constraint in checks, f"{constraint} missing from schema.sql"
    assert checks[constraint] == CHECK_VALUES[constraint]


def test_every_in_list_check_is_mirrored_in_python() -> None:
    assert set(schema_in_checks()) == set(CHECK_VALUES)


def test_budget_channels_check_equals_channel_enum() -> None:
    match = re.search(r"channels <@ ARRAY\[([^\]]*)\]", contract_text("schema.sql"))
    assert match
    assert set(re.findall(r"'([^']*)'", match.group(1))) == {c.value for c in m.Channel}


def test_label_pattern_in_sql_checks_equals_the_python_pattern() -> None:
    label_patterns = [p for p in schema_regex_literals() if p.startswith("^[a-z0-9]")]
    assert len(label_patterns) == 5  # model, experiment, team, budget id, budget scope_value
    assert set(label_patterns) == {m.LABEL_VALUE_PATTERN}


def test_reserved_models_are_named_in_the_model_check() -> None:
    sql = contract_text("schema.sql")
    for reserved in m.RESERVED_MODELS:
        assert f"'{reserved}'" in sql


def test_run_id_always_means_an_mlflow_run() -> None:
    tables = schema_tables()
    owners = {t for t, cols in tables.items() for c in cols if c.name == "run_id"}
    assert owners == {"ml_runs"}
    assert any(c.name == "engine_run_id" for c in tables["allocated_costs"])


def test_schema_is_idempotent_by_construction() -> None:
    sql = _sql_without_comments()
    creates = re.findall(r"^CREATE\b[^\n]*", sql, flags=re.MULTILINE)
    allowed = (
        "CREATE TABLE IF NOT EXISTS ",
        "CREATE INDEX IF NOT EXISTS ",
        "CREATE OR REPLACE VIEW ",
        "CREATE OR REPLACE FUNCTION ",
    )
    assert len(creates) > 10
    for statement in creates:
        assert statement.startswith(allowed), statement
    for destructive in ("DROP", "TRUNCATE", "DELETE", "ALTER TABLE .* DROP"):
        assert not re.search(rf"^\s*{destructive}\b", sql, flags=re.MULTILINE | re.IGNORECASE)
