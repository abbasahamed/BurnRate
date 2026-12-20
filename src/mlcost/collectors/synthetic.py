"""Loads synthetic FOCUS billing written by ``mlcost gen-billing``. Task 2.3 (Codex).

The generator (``mlcost.generators.synthetic_billing``) writes FOCUS-shaped Parquet. This
module reads it so it flows through the same normaliser as real exports
(``source = "synthetic"``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import polars as pl


def read_synthetic(path: str, since: datetime) -> pl.DataFrame:
    """Read generator output files under ``path`` changed since ``since``."""
    if since.utcoffset() is None:
        raise ValueError("since must be timezone-aware")
    root = Path(path)
    files = sorted(root.glob("*.parquet")) if root.is_dir() else [root]
    changed = [p for p in files if datetime.fromtimestamp(p.stat().st_mtime, UTC) >= since]
    return pl.read_parquet(changed) if changed else pl.DataFrame()
