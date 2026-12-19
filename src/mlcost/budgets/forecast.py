"""Month-end forecast and budget status. Task 3.4 (Claude Code).

Forecast = month-to-date spend + (remaining days x median of the last 7 complete days),
falling back to the mean when fewer than 7 days exist, and never below month-to-date.
All arithmetic in Decimal; percentages are ratios rounded to 2 places.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import polars as pl

from mlcost.models import Budget, BudgetStatus


def forecast_period_end(daily: pl.DataFrame, period_start: date, today: date) -> Decimal:
    """Forecast spend at the end of the period that starts on ``period_start``."""
    raise NotImplementedError("Task 3.4: forecast")


def budget_status(budget: Budget, daily: pl.DataFrame, today: date) -> BudgetStatus:
    """Spent, forecast, percentages and breached thresholds for one budget."""
    raise NotImplementedError("Task 3.4: budget status")
