"""``mlcost run``: collect, then reconcile and allocate. Tasks 2.4 and 3.1 (Claude Code).

Order of a run:

1. Call enabled collectors in :data:`COLLECTOR_ORDER`, recording the UTC days each touched.
2. For every day in (touched days union the last ``engine.lookback_days`` days): allocate,
   check conservation, then delete and re-insert ``allocated_costs`` and
   ``unallocated_details`` for that day in **one transaction**.
3. Record an ``engine_runs`` row with totals and the largest per-day drift.
"""

from __future__ import annotations

from typing import Final

from mlcost.config import MlcostConfig
from mlcost.models import EngineRun, Source

COLLECTOR_ORDER: Final = (
    Source.OPENCOST,
    Source.AWS_FOCUS,
    Source.GCP_BILLING,
    Source.SYNTHETIC,
    Source.MLFLOW,
    Source.PROM_USAGE,
)
"""Kubernetes cost first, then billing sources, then metadata (BUILD_PLAN task 2.4)."""


def run(config: MlcostConfig, days: int | None = None) -> EngineRun:
    """Run one collect + allocate pass and return its ``engine_runs`` record."""
    raise NotImplementedError("Tasks 2.4 + 3.1: runner")
