"""Daily spend spike detection. Task 3.4 (Claude Code).

A spike is yesterday's cost for a model above ``factor`` x the median of the previous
``window_days`` days and above ``min_daily_usd``. Results feed the ``mlcost_cost_spike_ratio``
gauge (``contracts/metrics.md``).
"""

from __future__ import annotations

from decimal import Decimal

import polars as pl

from mlcost.models import Spike


def detect_spikes(
    daily: pl.DataFrame,
    factor: float = 2.0,
    window_days: int = 7,
    min_daily_usd: Decimal = Decimal("1.0"),
) -> list[Spike]:
    """Return one Spike per model whose latest day breaks the threshold."""
    raise NotImplementedError("Task 3.4: spike detection")
