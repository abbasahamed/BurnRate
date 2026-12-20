"""Valid-by-default factories for contract models, plus repository paths.

Each factory builds a model that passes validation; tests override one field to probe a rule.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from mlcost.models import (
    AllocatedCost,
    Budget,
    CostLineItem,
    EngineRun,
    K8sAllocation,
    MLRun,
    UnallocatedDetail,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = REPO_ROOT / "contracts"

DAY = date(2026, 12, 1)
HASH = "a" * 64


def contract_text(name: str) -> str:
    """Read a file from contracts/."""
    return (CONTRACTS / name).read_text(encoding="utf-8")


def make_allocated_cost(**overrides: Any) -> AllocatedCost:
    fields: dict[str, Any] = {
        "day": DAY,
        "model": "churn-predictor",
        "experiment": "churn-xgb-v3",
        "team": "growth",
        "stage": "train",
        "env": "dev",
        "cost_type": "compute_cpu",
        "source": "opencost",
        "method": "direct",
        "amount_usd": Decimal("12.345678"),
    }
    fields.update(overrides)
    return AllocatedCost(**fields)


def make_cost_line_item(**overrides: Any) -> CostLineItem:
    fields: dict[str, Any] = {
        "source": "synthetic",
        "charge_period_start": datetime(2026, 12, 1, 0, tzinfo=UTC),
        "charge_period_end": datetime(2026, 12, 1, 1, tzinfo=UTC),
        "charge_category": "Usage",
        "billed_cost": Decimal("0.192000"),
        "effective_cost": Decimal("0.124800"),
        "provider": "Synthetic",
        "service_name": "Amazon Elastic Compute Cloud",
        "row_hash": HASH,
    }
    fields.update(overrides)
    return CostLineItem(**fields)


def make_k8s_allocation(**overrides: Any) -> K8sAllocation:
    fields: dict[str, Any] = {
        "day": DAY,
        "cluster": "kind-mlcost",
        "namespace": "ml-train",
        "pod": "trainer-abc12",
    }
    fields.update(overrides)
    return K8sAllocation(**fields)


def make_budget(**overrides: Any) -> Budget:
    fields: dict[str, Any] = {
        "id": "growth-team",
        "scope_type": "team",
        "scope_value": "growth",
        "amount_usd": 250,
    }
    fields.update(overrides)
    return Budget(**fields)


def make_unallocated_detail(**overrides: Any) -> UnallocatedDetail:
    fields: dict[str, Any] = {
        "day": DAY,
        "reason": "missing_label",
        "source": "opencost",
        "namespace": "ml-sandbox",
        "resource": "unlabelled-job",
        "amount_usd": Decimal("1.000000"),
    }
    fields.update(overrides)
    return UnallocatedDetail(**fields)


def make_engine_run(**overrides: Any) -> EngineRun:
    fields: dict[str, Any] = {
        "started_at": datetime(2026, 12, 2, 1, tzinfo=UTC),
        "days": [DAY],
        "status": "ok",
        "total_billed_usd": Decimal("10.000000"),
        "total_allocated_usd": Decimal("10.000000"),
        "max_day_drift_usd": Decimal("0.000000"),
    }
    fields.update(overrides)
    return EngineRun(**fields)


def make_ml_run(**overrides: Any) -> MLRun:
    fields: dict[str, Any] = {
        "run_id": "9f2c4e1a0b7d4c3e8f6a5b4c3d2e1f0a",
        "experiment_id": "1",
        "experiment_name": "churn-xgb-v3",
    }
    fields.update(overrides)
    return MLRun(**fields)
