"""AWS Data Exports (FOCUS) reader: local directory or ``s3://`` URI. Task 2.2 (Codex).

Reads Parquet and gzipped CSV. AWS sometimes rewrites a billing period's files, so seen object
keys and ETags are tracked in ``ingest_watermarks.cursor`` and changed files are re-read after
deleting that period's old rows for the source (in one transaction). ``boto3`` comes from the
optional ``aws`` extra and must be imported lazily inside the function.
"""

from __future__ import annotations

from datetime import datetime

import polars as pl


def read_aws_focus(path_or_s3_uri: str, since: datetime) -> pl.DataFrame:
    """Read FOCUS export files changed since ``since`` into one frame."""
    raise NotImplementedError("Task 2.2: AWS FOCUS reader")
