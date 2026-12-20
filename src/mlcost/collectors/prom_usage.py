"""Prometheus inference-request collector. Task 2.4 (Claude Code).

Runs the configured PromQL as an instant query at the end of a UTC day and returns
``{model: requests}`` for ``model_usage``. If Prometheus is down it logs and returns ``{}``,
so the run still completes.
"""

from __future__ import annotations

from datetime import date


def fetch_daily_requests(prom_url: str, day: date, query: str) -> dict[str, int]:
    """Requests per model for one UTC day."""
    raise NotImplementedError("Task 2.4: Prometheus usage collector")
