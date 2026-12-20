"""BigQuery billing export. Detailed resource identity is mandatory for GKE."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from importlib import import_module
from typing import Any

import polars as pl

from .focus import object_frame, utc_time


def _resource(row: dict[str, Any]) -> str | None:
    resource = row.get("resource") or {}
    raw = resource.get("global_name") or resource.get("name")
    if not raw:
        return None
    match = re.search(r"(?:^|/)projects/([^/]+)/zones/([^/]+)/instances/([^/]+)$", raw)
    if match:
        project, zone, name = match.groups()
        # Detailed exports may use a numeric instance ID in global_name.
        if name.isdigit():
            name = resource.get("name")
            if not name or "/" in name or name.isdigit():
                return str(raw)
        project_id = (row.get("project") or {}).get("id")
        if project.isdigit() and project_id:
            project = project_id
        return f"gce://{project}/{zone}/{name}"
    return str(raw)


def map_billing_row(row: dict[str, Any]) -> dict[str, Any]:
    """Use Decimal for the credit sum and round only in the shared normaliser."""
    cost = row.get("cost")
    try:
        with localcontext() as ctx:
            ctx.prec = 80
            effective = Decimal(str(cost)) + sum(
                Decimal(str(c["amount"])) for c in row.get("credits") or []
            )
    except (KeyError, ArithmeticError, TypeError):
        effective = None
    sku = row.get("sku") or {}
    usage = row.get("usage") or {}
    return {
        "ChargePeriodStart": row.get("usage_start_time"),
        "ChargePeriodEnd": row.get("usage_end_time"),
        "BilledCost": cost,
        "EffectiveCost": effective,
        "BillingCurrency": row.get("currency"),
        "ChargeCategory": {"regular": "Usage", "rounding_error": "Adjustment"}.get(
            str(row.get("cost_type")), row.get("cost_type")
        ),
        "ProviderName": "Google Cloud",
        "BillingAccountId": row.get("billing_account_id"),
        "SubAccountId": (row.get("project") or {}).get("id"),
        "ServiceName": (row.get("service") or {}).get("description"),
        "SkuId": sku.get("id"),
        "SkuDescription": sku.get("description"),
        "ResourceId": _resource(row),
        "RegionId": (row.get("location") or {}).get("region"),
        "ConsumedQuantity": usage.get("amount"),
        "ConsumedUnit": usage.get("unit"),
        "Tags": row.get("labels") or [],
        "ExportRow": row,
    }


def read_gcp_billing(
    project: str,
    dataset: str,
    table: str,
    since: datetime,
    *,
    until: datetime | None = None,
    client: Any = None,
    track_gke: bool = True,
    maximum_bytes_billed: int | None = None,
) -> pl.DataFrame:
    """Read [since, until) only. Standard exports require explicit non-GKE mode."""
    start, end = utc_time(since), utc_time(until or datetime.now(UTC))
    if start >= end:
        raise ValueError("Invalid billing window")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in (project, dataset, table)):
        raise ValueError("Invalid BigQuery identifier")
    bq = import_module("google.cloud.bigquery")
    if client is None:
        client = bq.Client(project=project)
    name = f"{project}.{dataset}.{table}"
    if track_gke and not any(
        f.name == "resource" and any(c.name == "global_name" for c in f.fields)
        for f in client.get_table(name).schema
    ):
        raise ValueError("GKE needs detailed billing export with resource.global_name")
    # BigQuery cannot parameterise identifiers. Only validated components enter the SQL.
    query = f"""SELECT TO_JSON_STRING(t) AS payload FROM `{name}` AS t
              WHERE usage_start_time >= @since AND usage_start_time < @until"""
    params = [
        bq.ScalarQueryParameter("since", "TIMESTAMP", start),
        bq.ScalarQueryParameter("until", "TIMESTAMP", end),
    ]

    def config(dry: bool) -> Any:
        return bq.QueryJobConfig(dry_run=dry, use_query_cache=False, query_parameters=params)

    estimate = client.query(query, job_config=config(True))
    print(f"BigQuery estimated bytes: {estimate.total_bytes_processed}", flush=True)
    if type(maximum_bytes_billed) is not int or maximum_bytes_billed <= 0:
        raise ValueError("Set a positive maximum_bytes_billed before execution")
    if (
        estimate.total_bytes_processed is None
        or estimate.total_bytes_processed > maximum_bytes_billed
    ):
        raise ValueError("Dry run exceeds maximum_bytes_billed or lacks an estimate")
    job = config(False)
    job.maximum_bytes_billed = maximum_bytes_billed
    rows = client.query(query, job_config=job).result()
    return object_frame(
        [map_billing_row(json.loads(r["payload"], parse_float=Decimal)) for r in rows]
    )
