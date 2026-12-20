"""Read one authoritative AWS export prefix without inferring CSV numeric types."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import polars as pl

from mlcost.models import CostLineItem, Source

from .focus import RejectedRow, SnapshotError, normalise_focus_frame, object_frame, utc_time


@dataclass(frozen=True)
class ExportObject:
    key: str
    etag: str
    modified: datetime
    fetch: Callable[[], bytes]

    def frame(self) -> pl.DataFrame:
        data = self.fetch()
        if self.key.lower().endswith(".parquet"):
            rows = import_module("pyarrow.parquet").read_table(io.BytesIO(data)).to_pylist()
            return object_frame(rows)
        if self.key.lower().endswith(".gz"):
            data = gzip.decompress(data)
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        names = reader.fieldnames or []
        if not names or len(names) != len(set(names)):
            raise ValueError("Missing or duplicate CSV headers")
        rows = list(reader)
        if any(None in r for r in rows):
            raise ValueError("Unexpected extra CSV fields")
        return pl.DataFrame(rows, schema=dict.fromkeys(names, pl.String))


def _supported(key: str) -> bool:
    return key.lower().endswith((".parquet", ".csv", ".csv.gz"))


def _local(path: Path) -> ExportObject:
    stat = path.stat()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def fetch() -> bytes:
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError("Billing file changed during collection")
        return data

    return ExportObject(
        str(path.resolve()), digest, datetime.fromtimestamp(stat.st_mtime, UTC), fetch
    )


def export_objects(uri: str, client: Any = None) -> Iterator[ExportObject]:
    if not uri.startswith("s3://"):
        path = Path(uri)
        if not path.exists():
            raise FileNotFoundError(path)
        for file in sorted(path.rglob("*")) if path.is_dir() else [path]:
            if file.is_file() and _supported(file.name):
                yield _local(file)
        return
    parsed = urlsplit(uri)
    if not parsed.netloc:
        raise ValueError("S3 bucket required")
    s3 = client if client is not None else import_module("boto3").client("s3")
    bucket = parsed.netloc

    def download(key: str, etag: str) -> bytes:
        body = s3.get_object(Bucket=bucket, Key=key, IfMatch=etag)["Body"]
        try:
            return bytes(body.read())
        finally:
            body.close()

    pages = s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=parsed.path.lstrip("/")
    )
    for page in pages:
        for obj in page.get("Contents", []):
            key, etag = obj["Key"], obj["ETag"]
            if _supported(key):
                yield ExportObject(
                    f"s3://{bucket}/{key}",
                    etag,
                    utc_time(obj["LastModified"]),
                    partial(download, key, etag),
                )


def read_aws_focus(path_or_s3_uri: str, since: datetime, *, client: Any = None) -> pl.DataFrame:
    """Standalone reader filters modification time. Collector uses the full version inventory."""
    start = utc_time(since)
    return object_frame(
        [
            r
            for obj in export_objects(path_or_s3_uri, client)
            if obj.modified >= start
            for r in obj.frame().iter_rows(named=True)
        ]
    )


def _windows(previous: list[list[str]], start: datetime, end: datetime) -> list[list[str]]:
    # Keep disjoint backfill requests disjoint. Never mark the gap as imported.
    intervals = [(utc_time(a), utc_time(b)) for a, b in previous] + [(start, end)]
    merged: list[tuple[datetime, datetime]] = []
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return [[a.isoformat(), b.isoformat()] for a, b in merged]


def snapshot(
    uri: str,
    start: datetime,
    end: datetime,
    previous: dict[str, Any],
    client: Any,
    rejected: list[RejectedRow],
) -> tuple[list[CostLineItem], set[str], dict[str, Any]]:
    """Version each object's contributions, including late rewrites outside this request.

    Objects can span periods and overlap one another. Remove only rows no longer
    supplied by any object. This retains sibling files and avoids month guesses.
    """
    if previous and previous.get("uri") != uri:
        raise ValueError("AWS watermark belongs to a different export")
    windows = _windows(previous.get("windows", []), start, end)
    ranges = [(utc_time(a), utc_time(b)) for a, b in windows]
    old = previous.get("objects", {})
    current: dict[str, Any] = {}
    items = []
    for obj in export_objects(uri, client):
        seen = old.get(obj.key)
        if seen and seen["etag"] == obj.etag and windows == previous["windows"]:
            current[obj.key] = seen
            continue
        frame = obj.frame()
        if seen and seen["hashes"] and frame.is_empty():
            raise ValueError("Refusing to erase charges on an empty object")
        result = normalise_focus_frame(frame, Source.AWS_FOCUS, "AWS", windows=ranges)
        rejected.extend(result.rejected)
        selected = result.items
        current[obj.key] = {"etag": obj.etag, "hashes": [item.row_hash for item in selected]}
        items.extend(selected)
    if old and not current:
        raise ValueError("Refusing to replace an export with an empty listing")
    stale = {h for obj in old.values() for h in obj["hashes"]}
    hashes: set[str] = set()
    for obj in current.values():
        for digest in obj["hashes"]:
            if digest in hashes:
                raise SnapshotError(
                    "Ambiguous duplicate billing rows: check export parts and source IDs"
                )
            hashes.add(digest)
        stale.difference_update(obj["hashes"])
    return items, stale, {"uri": uri, "windows": windows, "objects": current}
