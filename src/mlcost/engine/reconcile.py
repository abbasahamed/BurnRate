"""Node reconciliation: scale OpenCost list-price estimates to what was actually billed.

Task 3.1 (Claude Code). For each (day, node) with node billing rows, ``B`` is the sum of those
rows (aggregated before joining, credits included) and ``C`` the node's
``SUM(cpu_cost + gpu_cost + ram_cost)`` over its pods and idle rows. The denominator excludes
PV, network and LB cost, because an instance bill covers only compute and memory.

* ``C > 0``: ``factor = clamp(B / C, 0.05, 20)``, flagged outside ``[0.5, 2]``. Pod CPU, GPU
  and RAM are scaled by ``factor``; the signed residual ``R = B - factor * C`` (zero unless
  clamped, negative when the lower clamp lifts the scaled amount above the bill) goes to
  ``__unallocated__`` with reason ``reconciliation_residual``.
* ``C = 0``: no factor (``null``); the whole of ``B``, whatever its sign, is the residual.
  ``B = 0`` writes nothing.
* No billing row: factor 1, nothing replaced.

So the node's allocated compute is always exactly ``B``. Residual rows are exempt from the
"no negative output without a negative input" property. ``contracts/metrics.md`` has the
worked cases.
"""

from __future__ import annotations

import polars as pl


def reconciliation_factors(allocs: pl.DataFrame, items: pl.DataFrame) -> pl.DataFrame:
    """Return one row per (day, provider_id) with ``day, provider_id, factor, residual_usd``.

    ``factor`` is null when the node's compute denominator is zero.
    """
    raise NotImplementedError("Task 3.1: reconciliation factors")
