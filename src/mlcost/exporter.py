"""Prometheus exporter for ``/metrics``. Task 3.3 (Claude Code).

A custom ``prometheus_client`` collector that queries PostgreSQL on scrape (cached for 60 s)
and exposes exactly the metrics in ``contracts/metrics.md``. It never uses ``pod``,
``run_id``, ``resource_id`` or any other forbidden label.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry
from psycopg_pool import ConnectionPool


def build_registry(pool: ConnectionPool, cache_seconds: float = 60.0) -> CollectorRegistry:
    """Return a registry holding the BurnRate collector."""
    raise NotImplementedError("Task 3.3: metrics exporter")
