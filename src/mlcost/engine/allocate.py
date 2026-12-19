"""Allocation of one UTC day's cost to models, shared and unallocated. Task 3.1 (Claude Code).

Implements BUILD_PLAN section 9, steps 1 to 7: pick the cost column, split node and non-node
billing rows, reconcile, classify pod rows (direct, shared pool, unallocated), allocate
non-node billing rows by tag, spread the shared pool, and round with the largest-remainder
method. ``contracts/metrics.md`` defines the conservation input this output must equal.

The result carries the facts, the matching ``unallocated_details`` rows, the engine's own
``input(day)`` and any warnings, so the runner writes both tables without reconstructing
attribution and the conservation checker can compare against an independent recomputation.
"""

from __future__ import annotations

from datetime import date

import polars as pl

from mlcost.config import EngineConfig
from mlcost.models import AllocationResult


def allocate(
    day: date,
    allocs: pl.DataFrame,
    items: pl.DataFrame,
    runs: pl.DataFrame,
    cfg: EngineConfig,
) -> AllocationResult:
    """Allocate one UTC day. Pure: the same input always gives the same output."""
    raise NotImplementedError("Task 3.1: allocation engine")
