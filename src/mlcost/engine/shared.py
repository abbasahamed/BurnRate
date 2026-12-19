"""Shared and idle cost policies: proportional, even, none. Task 3.1 (Claude Code).

The shared pool of a (day, cluster) holds idle rows, pods in ``engine.shared_namespaces`` and
cluster-level fees. ``proportional`` spreads it by direct Kubernetes cost over the
(model, team, stage, env) groups active that day. ``even`` splits it equally per active model.
``none`` (or no active model) keeps one ``__shared__`` row. Remainders from rounding to 6
places go to the largest recipient (largest-remainder method), so the parts always sum exactly
to the pool.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import polars as pl

from mlcost.models import AllocatedCost, SharedPolicy, Source


def spread_shared_pool(
    day: date,
    pool_usd: Decimal,
    direct_k8s: pl.DataFrame,
    policy: SharedPolicy,
    source: Source,
) -> list[AllocatedCost]:
    """Spread one cluster-day shared pool according to ``policy``."""
    raise NotImplementedError("Task 3.1: shared pool policies")


def largest_remainder(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split ``total`` by ``weights`` into 6-place amounts that sum exactly to ``total``."""
    raise NotImplementedError("Task 3.1: largest-remainder rounding")
