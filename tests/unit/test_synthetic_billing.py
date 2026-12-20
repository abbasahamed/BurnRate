"""Cross-check the on-disk export with an independent Parquet reader."""

import csv
import json
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from mlcost.cli import app
from mlcost.collectors.synthetic import read_synthetic
from mlcost.generators.synthetic_billing import generate
from mlcost.models import FOCUS_COLUMNS

END = date(2024, 3, 1)
MICRO = Decimal("0.000001")


def test_export(tmp_path: Path) -> None:
    truth = generate(tmp_path, end_day=END)
    path = tmp_path / "billing.parquet"
    table = pq.read_table(path)
    assert table.column_names == list(FOCUS_COLUMNS)
    assert path.stat().st_size + truth.stat().st_size < 20_000_000
    tagged = Counter()
    by_day = defaultdict(list)
    for r in table.to_pylist():
        start = r["ChargePeriodStart"]
        assert start.utcoffset() == timedelta(0)
        by_day[start.date()].append(r)
        assert r["BillingCurrency"] == "USD"
        assert r["EffectiveCost"] == r["BilledCost"]
        assert r["EffectiveCost"].as_tuple().exponent == -6
        tags = json.loads(r["Tags"])
        if tags:
            model = tags["ml-model"]
            team = "risk" if model == "fraud-detector" else "growth"
            assert tags["ml-team"] == team
            cost = "storage" if r["ServiceName"] == "Amazon S3" else "managed_service"
            tagged[(str(start.date()), model, team, cost, str(r["EffectiveCost"]))] += 1
    assert set(by_day) == {END - timedelta(days=i) for i in range(90)}
    with truth.open() as f:
        reader = csv.reader(f)
        assert next(reader) == ["day", "model", "team", "cost_type", "true_amount_usd"]
        assert Counter(map(tuple, reader)) == tagged
    assert tagged.total() == 450
    credits = []
    for rows in by_day.values():
        usage = noise = Decimal(0)
        tax = []
        hours = set()
        for r in rows:
            amount = r["EffectiveCost"]
            node = r["ResourceId"]
            duration = r["ChargePeriodEnd"] - r["ChargePeriodStart"]
            if node.startswith("kind://"):
                assert duration == timedelta(hours=1)
                hours.add((node, r["ChargePeriodStart"].hour))
                assert r["ListCost"] == Decimal("0.192")
                assert amount == Decimal("0.0672" if node == "kind://mlcost-worker" else "0.192")
            else:
                assert duration == timedelta(days=1)
            if r["ChargeCategory"] == "Tax":
                tax.append(amount)
            elif r["ChargeCategory"] == "Credit":
                credits.append(amount)
            else:
                usage += amount
                if not node.startswith("kind://") and not json.loads(r["Tags"]):
                    noise += amount
        assert hours == {
            (n, h) for n in ("kind://mlcost-worker", "kind://mlcost-worker2") for h in range(24)
        }
        assert tax == [(usage * Decimal("0.18")).quantize(MICRO)]
        assert 3 * usage <= 100 * noise <= 8 * usage
    assert credits == [Decimal("-0.5")] * 3


def test_repeat(tmp_path: Path) -> None:
    for name, seed in [("a", 42), ("b", 42), ("c", 43)]:
        generate(tmp_path / name, 3, seed, END)
    for name in ("billing.parquet", "ground_truth.csv"):
        a, b, c = ((tmp_path / d / name).read_bytes() for d in "abc")
        assert a == b and a != c


def test_spike_and_loader(tmp_path: Path) -> None:
    def prices(spike: date) -> list[Decimal]:
        generate(tmp_path, 3, end_day=END, spike_day=spike, node_names=["east"])
        frame = read_synthetic(str(tmp_path), datetime(2000, 1, 1, tzinfo=UTC))
        assert frame.filter(frame["ResourceId"] == "kind://east").height == 72
        return frame.filter(frame["ServiceName"] == "BigQuery")["EffectiveCost"].to_list()

    a, b, c = prices(END)
    x, y, z = prices(date(2024, 2, 29))
    assert (a, b * 4, c) == (x, y, z * 4)
    assert read_synthetic(str(tmp_path), datetime(2999, 1, 1, tzinfo=UTC)).is_empty()


def test_discovery(tmp_path: Path) -> None:
    data = {"items": [{"metadata": {"name": "west", "labels": {"kind.mlcost/pool": "gpu"}}}]}
    with patch("subprocess.check_output", side_effect=["kind-mlcost", json.dumps(data)]) as run:
        result = CliRunner().invoke(
            app, ["gen-billing", "--nodes-from-kubectl", "--days", "1", "--out-dir", str(tmp_path)]
        )
    assert result.exit_code == 0
    assert "kind-mlcost" in run.call_args.args[0]
    nodes = [
        r
        for r in pq.read_table(tmp_path / "billing.parquet").to_pylist()
        if r["ResourceId"] == "kind://west"
    ]
    assert len(nodes) == 24 and all(r["ListCost"] == Decimal("1.006") for r in nodes)


@pytest.mark.parametrize(
    "args",
    [
        ["--days", "0"],
        ["--node", "kind://bad"],
        ["--node", "a", "--node", "a"],
        ["--end-day", "bad"],
        ["--end-day", "2024-03-01", "--spike-day", "2024-03-02"],
    ],
)
def test_invalid(args: list[str], tmp_path: Path) -> None:
    assert (
        CliRunner().invoke(app, ["gen-billing", "--out-dir", str(tmp_path), *args]).exit_code == 2
    )
    assert not list(tmp_path.iterdir())
