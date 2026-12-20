"""Shared and idle cost policies: proportional, even, none. Task 3.1 (Claude Code).

The shared pool of a (day, cluster) holds idle rows, pods in ``engine.shared_namespaces`` and
cluster-level fees. ``proportional`` spreads it by direct Kubernetes cost over the
(model, team, stage, env) groups active that day. ``even`` splits it equally per active model.
``none`` (or no active model) keeps one ``__shared__`` row. Even spreading leaves ``stage``
empty, so evenly spread cost never reaches serve-stage unit costs. Zero or negative weights are
excluded from ``proportional``; if no positive weight remains the pool is kept as
``__shared__``.

Rounding uses the largest-remainder (Hamilton) method in micro-dollars: every part is first
rounded toward zero, then the leftover units go one each to the parts with the largest
fractional remainders, ties broken by the larger weight, then by sort order of the recipient
key. This is not "all leftovers to the largest recipient": for 3 micro-dollars over weights
5, 3, 2 it gives 1, 1, 1, not 3, 0, 0. A negative pool (net credits) is split the same way on
its absolute value and negated, so the parts always sum exactly to the pool.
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
    """Split ``total`` by ``weights`` into 6-place amounts that sum exactly to ``total``.

    Largest-remainder method with the tie-break described in the module docstring.
    """
    raise NotImplementedError("Task 3.1: largest-remainder rounding")
