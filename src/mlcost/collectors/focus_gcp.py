"""GCP standard billing export (BigQuery) reader. Task 2.2 (Codex).

Maps the standard export table onto the FOCUS subset (see the GCP table in
``contracts/focus_columns.md``). Uses a parameterised query with a partition filter and runs a
dry run first to print the bytes it will scan. ``google-cloud-bigquery`` comes from the
optional ``gcp`` extra and must be imported lazily inside the function.
"""

from __future__ import annotations

from datetime import datetime

import polars as pl


def read_gcp_billing(project: str, dataset: str, table: str, since: datetime) -> pl.DataFrame:
    """Read billing rows with ``usage_start_time >= since`` into one frame."""
    raise NotImplementedError("Task 2.2: GCP billing export reader")
