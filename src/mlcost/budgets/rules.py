"""PrometheusRule rendering from budgets. Task 3.4 (Claude Code).

Renders ``MLCostBudgetThreshold<N>`` per threshold and ``MLCostBudgetForecastOver`` per budget,
over the metric names in ``contracts/metrics.md``.
"""

from __future__ import annotations

from mlcost.models import Budget


def render_prometheus_rules(budgets: list[Budget]) -> str:
    """Return a PrometheusRule manifest (YAML) for ``budgets``."""
    raise NotImplementedError("Task 3.4: rule rendering")
