"""Every module exposes the signatures of BUILD_PLAN section 8.3, so tasks can build in parallel.

Only names and parameter order are checked, not behaviour: the stubs are replaced by real code
as each task lands, and this test must keep passing when they are.
"""

from __future__ import annotations

import importlib
import inspect

import pytest

from mlcost.collectors.base import Collector
from mlcost.collectors.opencost import OpenCostCollector

SIGNATURES = [
    (
        "mlcost.collectors.opencost",
        "fetch_allocations",
        ["base_url", "day", "cluster", "timeout_s"],
    ),
    ("mlcost.collectors.focus", "normalise_focus_frame", ["df", "source", "provider"]),
    ("mlcost.collectors.focus_aws", "read_aws_focus", ["path_or_s3_uri", "since"]),
    ("mlcost.collectors.focus_gcp", "read_gcp_billing", ["project", "dataset", "table", "since"]),
    ("mlcost.collectors.mlflow_meta", "fetch_runs", ["tracking_uri", "since"]),
    ("mlcost.collectors.prom_usage", "fetch_daily_requests", ["prom_url", "day", "query"]),
    ("mlcost.engine.reconcile", "reconciliation_factors", ["allocs", "items"]),
    ("mlcost.engine.allocate", "allocate", ["day", "allocs", "items", "runs", "cfg"]),
    (
        "mlcost.engine.invariants",
        "check_conservation",
        ["day", "items", "allocs", "out", "tolerance_usd"],
    ),
    ("mlcost.budgets.forecast", "forecast_period_end", ["daily", "period_start", "today"]),
    ("mlcost.budgets.forecast", "budget_status", ["budget", "daily", "today"]),
    ("mlcost.budgets.anomaly", "detect_spikes", ["daily", "factor", "window_days"]),
    ("mlcost.budgets.rules", "render_prometheus_rules", ["budgets"]),
    ("mlcost.cli", "main", []),
]


@pytest.mark.parametrize(("module", "name", "params"), SIGNATURES)
def test_signature(module: str, name: str, params: list[str]) -> None:
    func = getattr(importlib.import_module(module), name)
    actual = list(inspect.signature(func).parameters)
    # Later tasks may append optional parameters, never rename or reorder the planned ones.
    assert actual[: len(params)] == params


def test_defaults_from_the_plan() -> None:
    from decimal import Decimal

    from mlcost.budgets.anomaly import detect_spikes
    from mlcost.collectors.opencost import fetch_allocations
    from mlcost.engine.invariants import check_conservation

    assert inspect.signature(fetch_allocations).parameters["timeout_s"].default == 30
    assert inspect.signature(check_conservation).parameters["tolerance_usd"].default == Decimal(
        "0.01"
    )
    spikes = inspect.signature(detect_spikes).parameters
    assert spikes["factor"].default == 2.0
    assert spikes["window_days"].default == 7


def test_opencost_collector_satisfies_the_protocol() -> None:
    collector = OpenCostCollector("http://opencost:9003", "kind-mlcost", "postgresql://x")
    assert isinstance(collector, Collector)


@pytest.mark.parametrize(
    "module",
    [
        "mlcost.api.app",
        "mlcost.api.deps",
        "mlcost.exporter",
        "mlcost.runner",
        "mlcost.engine.shared",
        "mlcost.collectors.synthetic",
        "mlcost.generators.synthetic_billing",
    ],
)
def test_every_module_imports_and_has_a_docstring(module: str) -> None:
    imported = importlib.import_module(module)
    assert imported.__doc__ and imported.__doc__.strip()
