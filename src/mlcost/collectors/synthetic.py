"""Loads synthetic FOCUS billing written by ``mlcost gen-billing``. Task 2.3 (Codex).

The generator (``mlcost.generators.synthetic_billing``) writes FOCUS-shaped Parquet. This
module reads it so it flows through the same normaliser as real exports
(``source = "synthetic"``).
"""

from __future__ import annotations

from datetime import datetime

import polars as pl


def read_synthetic(path: str, since: datetime) -> pl.DataFrame:
    """Read generator output files under ``path`` changed since ``since``."""
    raise NotImplementedError("Task 2.3: synthetic billing loader")
