"""Seeded FOCUS fixtures and per-charge allocation truth."""

from __future__ import annotations

import csv
import json
import random
import re
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl

from mlcost.models import to_money

RATES = {"m5.xlarge": Decimal("0.192"), "g5.xlarge": Decimal("1.006")}
TEAMS = {"fraud-detector": "risk", "reco-ranker": "growth", "churn-predictor": "growth"}
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


def discover_nodes() -> tuple[list[str], set[str]]:
    """Pin both kubectl operations to the selected kind cluster."""
    context = subprocess.check_output(
        ["kubectl", "config", "current-context"], text=True, timeout=10
    ).strip()
    if not context.startswith("kind-"):
        raise ValueError("Select a kind context")
    data = json.loads(
        subprocess.check_output(
            ["kubectl", "--context", context, "get", "nodes", "-o", "json"], timeout=15
        )
    )
    nodes = [item["metadata"] for item in data["items"]]
    return [n["name"] for n in nodes], {
        n["name"] for n in nodes if n.get("labels", {}).get("kind.mlcost/pool") == "gpu"
    }


def _charges(
    start: datetime, nodes: list[str], gpu: set[str], rng: random.Random, index: int, spike: bool
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    subtotal = Decimal(0)

    def add(
        service: str,
        category: str,
        resource: str,
        price: Decimal,
        quantity: Decimal = Decimal(1),
        unit: str = "item",
        model: str = "",
        *,
        hour: int | None = None,
        sku: str = "",
        spot: bool = False,
        kind: str = "Usage",
    ) -> None:
        nonlocal subtotal
        begin = start + HOUR * (hour or 0)
        tags = (
            {
                "ml-model": model,
                "ml-team": TEAMS[model],
                "ml-experiment": "baseline",
                "ml-stage": "serve" if category == "Managed Service" else "train",
            }
            if model
            else {}
        )
        listed = price * quantity
        amount = to_money(listed * Decimal("0.35") if spot else listed)
        subtotal += amount
        rows.append(
            {
                "BilledCost": amount,
                "EffectiveCost": amount,
                "ListCost": to_money(listed),
                "BillingCurrency": "USD",
                "ChargePeriodStart": begin,
                "ChargePeriodEnd": begin + (DAY if hour is None else HOUR),
                "ChargeCategory": kind,
                "ProviderName": "Synthetic",
                "BillingAccountId": "demo",
                "SubAccountId": "local",
                "ServiceName": service,
                "ServiceCategory": category,
                "ResourceId": resource,
                "ResourceName": resource.removeprefix("kind://"),
                "RegionId": "local",
                "SkuId": sku or service,
                "ConsumedQuantity": quantity,
                "ConsumedUnit": unit,
                "Tags": json.dumps(tags, sort_keys=True),
            }
        )

    worker = next((n for n in nodes if not n.endswith("control-plane")), None)
    for node in nodes:
        instance = "g5.xlarge" if node in gpu else "m5.xlarge"
        spot = node == worker
        for hour in range(24):
            add(
                "Amazon Elastic Compute Cloud",
                "Compute",
                "kind://" + node,
                RATES[instance],
                unit="hour",
                hour=hour,
                sku=instance + ("-spot" if spot else "-on-demand"),
                spot=spot,
            )
    for model in TEAMS:
        add(
            "Amazon S3",
            "Storage",
            "bucket/" + model,
            Decimal("0.023"),
            to_money(Decimal(300 + index) / 30),
            "GB-month",
            model,
        )
    scanned = Decimal(rng.randint(10, 80)) / 100
    add(
        "BigQuery",
        "Managed Service",
        "query/reco",
        Decimal("5"),
        scanned * (4 if spike else 1),
        "TB",
        "reco-ranker",
    )
    add(
        "Amazon SageMaker",
        "Managed Service",
        "endpoint/fraud",
        Decimal("0.12"),
        Decimal(24),
        "hour",
        "fraud-detector",
    )
    # Solve noise / (base + noise) = percentage / 100, away from rounding edges.
    percentage = rng.randint(4, 7)
    noise = to_money(subtotal * percentage / (100 - percentage))
    nat = to_money(noise / 2)
    add("NAT Gateway", "Networking", "nat", nat)
    add("Dev VM", "Compute", "dev", noise - nat)
    add("GST", "Tax", "gst", subtotal * Decimal("0.18"), kind="Tax")
    if index % 30 == 0:
        add("Promotional credit", "Other", "promo", Decimal("-0.50"), kind="Credit")
    return rows


def generate(
    out_dir: Path,
    days: int = 90,
    seed: int = 42,
    end_day: date | None = None,
    node_names: list[str] | None = None,
    *,
    spike_day: date | None = None,
    gpu_nodes: set[str] | None = None,
) -> Path:
    """Write an inclusive UTC range. Return the tagged truth CSV path."""
    if days < 1:
        raise ValueError("days must be positive")
    end = end_day or datetime.now(UTC).date() - DAY
    first = end - DAY * (days - 1)
    spike = spike_day or first + DAY * (days // 2)
    if not first <= spike <= end:
        raise ValueError("spike outside requested dates")
    nodes = sorted(node_names if node_names is not None else ["mlcost-worker", "mlcost-worker2"])
    gpu = gpu_nodes or set()
    if (
        not nodes
        or len(set(nodes)) != len(nodes)
        or not gpu.issubset(nodes)
        or any(
            len(node) > 253
            or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in node.split(".")
            )
            for node in nodes
        )
    ):
        raise ValueError("invalid node selection")
    rng = random.Random(seed)
    rows = []
    for i in range(days):
        day = first + DAY * i
        rows.extend(
            _charges(
                datetime.combine(day, datetime.min.time(), UTC), nodes, gpu, rng, i, day == spike
            )
        )
    frame = pl.DataFrame(
        rows,
        schema_overrides={
            "BilledCost": pl.Decimal(18, 6),
            "EffectiveCost": pl.Decimal(18, 6),
            "ListCost": pl.Decimal(18, 6),
            "ConsumedQuantity": pl.Decimal(24, 6),
        },
    ).sort("ChargePeriodStart", "ResourceId")
    out_dir.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(out_dir / "billing.parquet", row_group_size=4096, compression="zstd")
    truth = out_dir / "ground_truth.csv"
    with truth.open("w", encoding="utf8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["day", "model", "team", "cost_type", "true_amount_usd"])
        for row in frame.iter_rows(named=True):
            tags = json.loads(row["Tags"])
            if tags:
                writer.writerow(
                    [
                        row["ChargePeriodStart"].date(),
                        tags["ml-model"],
                        tags["ml-team"],
                        "storage" if row["ServiceCategory"] == "Storage" else "managed_service",
                        format(row["EffectiveCost"], ".6f"),
                    ]
                )
    return truth


def main(argv: list[str] | None = None) -> int:
    """Use the same options for the repository script and installed CLI."""
    from mlcost.cli import app

    app(args=["gen-billing", *(sys.argv[1:] if argv is None else argv)], standalone_mode=False)
    return 0
