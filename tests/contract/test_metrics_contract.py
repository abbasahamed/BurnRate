"""contracts/metrics.md follows the naming and cardinality rules."""

from __future__ import annotations

import re

from contract_parsing import backticked, markdown_table

PLAN_METRICS = {
    "mlcost_allocated_cost_usd",
    "mlcost_allocated_cost_daily_usd",
    "mlcost_unallocated_cost_usd",
    "mlcost_unallocated_ratio",
    "mlcost_budget_amount_usd",
    "mlcost_budget_spent_usd",
    "mlcost_budget_forecast_usd",
    "mlcost_cost_per_1k_requests_usd",
    "mlcost_ingest_last_success_timestamp_seconds",
    "mlcost_ingest_rows_total",
    "mlcost_engine_conservation_drift_usd",
    "mlcost_engine_run_duration_seconds",
}
FORBIDDEN_LABELS = {
    "run_id",
    "engine_run_id",
    "pod",
    "resource_id",
    "resource",
    "namespace",
    "node",
    "provider_id",
}


def _metrics() -> dict[str, tuple[str, list[str]]]:
    table = markdown_table("metrics.md", "metrics")
    return {backticked(row[0])[0]: (row[1], backticked(row[2])) for row in table}


def test_every_metric_from_the_build_plan_is_defined() -> None:
    assert set(_metrics()) >= PLAN_METRICS


def test_names_are_unique_and_prefixed() -> None:
    names = [backticked(row[0])[0] for row in markdown_table("metrics.md", "metrics")]
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"mlcost_[a-z0-9_]+", name) for name in names)


def test_types_and_suffixes() -> None:
    for name, (kind, _labels) in _metrics().items():
        assert kind in {"gauge", "counter", "histogram"}, name
        assert (kind == "counter") == name.endswith("_total"), name
        if name.endswith("_usd"):
            assert kind == "gauge", name


def test_no_high_cardinality_labels() -> None:
    for name, (_kind, labels) in _metrics().items():
        assert not FORBIDDEN_LABELS & set(labels), name
        assert all(re.fullmatch(r"[a-z_]+", label) for label in labels), name


def test_experiment_label_only_on_the_monthly_gauge() -> None:
    with_experiment = {n for n, (_k, labels) in _metrics().items() if "experiment" in labels}
    assert with_experiment == {"mlcost_allocated_cost_usd"}


def test_budget_metrics_share_labels() -> None:
    metrics = _metrics()
    budget = [metrics[n][1] for n in metrics if n.startswith("mlcost_budget_")]
    assert budget and all(labels == ["budget_id", "scope_type", "scope_value"] for labels in budget)
