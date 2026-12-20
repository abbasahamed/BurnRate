"""OpenCost ``/allocation`` collector. Task 2.1 (Claude Code).

Calls ``GET /allocation?window=<UTC day>&step=1d&aggregate=pod&includeIdle=true`` and maps
every allocation to :class:`~mlcost.models.K8sAllocation`. Floats are converted to Decimal via
``str()`` then rounded once with :func:`~mlcost.models.to_money`. Idle rows get
``pod = "__idle__"``. Sanitised label keys (``label_ml_model``) are mapped back to the canonical
hyphenated keys of ``contracts/labels.md``. Today's partial day is marked ``provisional``.
"""

from __future__ import annotations

from datetime import date, datetime

from mlcost.models import CollectResult, K8sAllocation, Source


def fetch_allocations(
    base_url: str, day: date, cluster: str, timeout_s: float = 30
) -> list[K8sAllocation]:
    """Fetch one UTC day of per-pod allocations (with retries on 5xx and connection errors)."""
    raise NotImplementedError("Task 2.1: OpenCost /allocation client")


class OpenCostCollector:
    """Upserts OpenCost allocations into ``k8s_allocations`` (ON CONFLICT DO UPDATE)."""

    source = Source.OPENCOST

    def __init__(self, base_url: str, cluster: str, database_url: str) -> None:
        self.base_url = base_url
        self.cluster = cluster
        self.database_url = database_url

    def collect(self, since: datetime, until: datetime) -> CollectResult:
        raise NotImplementedError("Task 2.1: OpenCost collector")
