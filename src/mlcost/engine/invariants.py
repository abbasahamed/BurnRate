"""Conservation checks (``contracts/metrics.md``). Task 3.1 (Claude Code).

``check_conservation`` recomputes ``input(day)`` from the raw inputs and the engine config
(which cost column, whether nodes are reconciled), independently of the engine's own
``AllocationResult.conservation_input_usd``, and returns the absolute drift between that and
the output total. The runner fails the day (rolls back its writes) when the drift exceeds the
tolerance, which may never exceed ``0.01`` USD.

``check_unallocated_details`` checks the second invariant: for every (day, reason, source) the
``unallocated_details`` amounts sum exactly to the ``__unallocated__`` facts.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import polars as pl

from mlcost.config import EngineConfig
from mlcost.models import AllocatedCost, UnallocatedDetail


def check_conservation(
    day: date,
    items: pl.DataFrame,
    allocs: pl.DataFrame,
    out: list[AllocatedCost],
    tolerance_usd: Decimal = Decimal("0.01"),
    *,
    cfg: EngineConfig,
) -> Decimal:
    """Return ``|sum(out) - input(day)|``. Raises if it exceeds ``tolerance_usd``.

    ``cfg`` decides ``input(day)``: ``use_effective_cost`` picks the cost column and
    ``reconcile_nodes`` decides whether node billing rows replace or are excluded in favour of
    OpenCost estimates. ``tolerance_usd`` above ``0.01`` is a ``ValueError``.
    """
    raise NotImplementedError("Task 3.1: conservation check")


def check_unallocated_details(out: list[AllocatedCost], details: list[UnallocatedDetail]) -> None:
    """Raise unless details and ``__unallocated__`` facts agree per (day, reason, source)."""
    raise NotImplementedError("Task 3.1: unallocated details invariant")
