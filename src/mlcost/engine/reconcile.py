"""Node reconciliation: scale OpenCost list-price estimates to what was actually billed.

Task 3.1 (Claude Code). For each (day, node):
``factor = billed node cost / SUM(cpu_cost + gpu_cost + ram_cost)`` over the node's pods and
idle rows. The denominator excludes PV, network and LB cost, because an instance bill covers
only compute and memory; this keeps the scaled amounts equal to the bill. The factor defaults
to 1 when a node has no billing row, is clamped to ``[0.05, 20]``, and is flagged outside
``[0.5, 2]``. Clamping residuals go to ``__unallocated__`` (``reconciliation_residual``).
"""

from __future__ import annotations

import polars as pl


def reconciliation_factors(allocs: pl.DataFrame, items: pl.DataFrame) -> pl.DataFrame:
    """Return one row per (day, provider_id) with columns ``day, provider_id, factor``."""
    raise NotImplementedError("Task 3.1: reconciliation factors")
