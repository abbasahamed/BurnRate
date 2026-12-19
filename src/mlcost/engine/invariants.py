"""Conservation checks (``contracts/metrics.md``). Task 3.1 (Claude Code).

``check_conservation`` returns the absolute drift between the output total and the
conservation input for one day. The runner fails the day (rolls back its writes) when the
drift exceeds the tolerance.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import polars as pl

from mlcost.models import AllocatedCost


def check_conservation(
    day: date,
    items: pl.DataFrame,
    allocs: pl.DataFrame,
    out: list[AllocatedCost],
    tolerance_usd: Decimal = Decimal("0.01"),
) -> Decimal:
    """Return ``|sum(out) - input(day)|``. Raises if it exceeds ``tolerance_usd``."""
    raise NotImplementedError("Task 3.1: conservation check")
