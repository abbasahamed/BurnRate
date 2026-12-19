"""GCP billing export (BigQuery) reader. Task 2.2 (Codex).

Maps the **detailed** (resource-level) export table onto the FOCUS subset (see the GCP section
of ``contracts/focus_columns.md``). The standard export has no resource columns, so GKE node
rows could not be matched and would be double counted: fail clearly when the table lacks the
``resource`` columns. Normalise node ``resource_id`` values to
``gce://<project>/<zone>/<name>``. Uses a parameterised query with a partition filter and runs
a dry run first to print the bytes it will scan. ``google-cloud-bigquery`` comes from the
optional ``gcp`` extra and must be imported lazily inside the function.
"""

from __future__ import annotations

from datetime import datetime

import polars as pl


def read_gcp_billing(project: str, dataset: str, table: str, since: datetime) -> pl.DataFrame:
    """Read billing rows with ``usage_start_time >= since`` into one frame."""
    raise NotImplementedError("Task 2.2: GCP billing export reader")
