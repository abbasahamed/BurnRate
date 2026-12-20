import csv
import gzip
import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from mlcost.collectors.focus import normalise_focus_frame
from mlcost.collectors.focus_aws import read_aws_focus
from mlcost.collectors.focus_gcp import read_gcp_billing
from mlcost.models import FOCUS_REQUIRED_COLUMNS, Source

START = datetime(2026, 1, 1, tzinfo=UTC)
ROW = dict(
    ChargePeriodStart="2026-01-01T01:00:00+01:00",
    ChargePeriodEnd="2026-01-02T00:00:00Z",
    BilledCost="1.2345645",
    EffectiveCost="1.2345655",
    ServiceName="Compute",
    ProviderName="AWS",
    ChargeCategory="Usage",
)


def norm(frame):
    return normalise_focus_frame(frame, Source.AWS_FOCUS, "AWS")


@pytest.mark.parametrize("missing", sorted(FOCUS_REQUIRED_COLUMNS))
def test_required_fields(missing):
    result = norm(pl.DataFrame([ROW, {**ROW, missing: None}]))
    assert len(result.items) == 1
    assert result.rejected[0].row_index == 1
    assert missing in result.rejected[0].reason


@pytest.mark.parametrize(
    "bad",
    [
        {"ChargePeriodEnd": "2026-01-01T00:00:00Z"},
        {"ChargePeriodStart": "2026-01-01"},
        {"Tags": "not json"},
        {"Tags": '{"ML-MODEL":"one","user:ml-model":"two"}'},
        {"ChargeCategory": "unknown"},
        {"BilledCost": "NaN"},
        {"EffectiveCost": "1e20"},
    ],
)
def test_dead_letter(bad):
    assert len(norm(pl.DataFrame([{**ROW, **bad}])).rejected) == 1


def test_canonical_source_hash():
    expected = hashlib.sha256(
        json.dumps(ROW, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert norm(pl.DataFrame([dict(reversed(ROW.items()))])).items[0].row_hash == expected
    assert norm(pl.DataFrame([{**ROW, "extra": "id"}])).items[0].row_hash != expected


def test_csv_aliases_and_precision(tmp_path):
    row = {k.upper(): v for k, v in ROW.items()}
    row["aMortized_cost"] = row.pop("EFFECTIVECOST")
    row["chargeTYPE"] = "Refund"
    del row["CHARGECATEGORY"]
    row.update(
        Tags='{"User:ML-Model":"a"}',
        ResourceId="arn:aws:ec2:us-east-1:001:instance/i-abc",
        AvailabilityZone="us-east-1a",
        BillingAccountId="001",
        BillingCurrency="CAD",
    )
    with gzip.open(tmp_path / "data.csv.gz", "wt") as f:
        writer = csv.DictWriter(f, fieldnames=list(row))
        writer.writeheader()
        writer.writerows(
            [row, {**row, "chargeTYPE": "Tax", "Tags": ""}, {**row, "BILLEDCOST": "n/a"}]
        )
    result = norm(read_aws_focus(str(tmp_path), START - timedelta(days=3650)))
    a, b = result.items
    assert a.billing_account_id == "001" and a.billing_currency == "CAD"
    assert a.resource_id == "aws:///us-east-1a/i-abc"
    assert a.tags == {"ml-model": "a"} and b.tags == {}
    assert a.charge_category == "Credit" and b.charge_category == "Tax"
    assert a.charge_period_start == START
    assert (a.billed_cost, a.effective_cost) == (Decimal("1.234564"), Decimal("1.234566"))
    assert result.rejected[0].row_index == 2


@pytest.mark.parametrize(
    "kind", [pa.map_(pa.string(), pa.string()), pa.struct([("user:ml-team", pa.string())])]
)
def test_parquet(tmp_path, kind):
    table = pa.Table.from_pylist([{**ROW, "BilledCost": Decimal("999999999999.000001")}])
    table = table.append_column("Tags", pa.array([{"user:ml-team": "growth"}], type=kind))
    pq.write_table(table, tmp_path / "bill.parquet")
    item = norm(read_aws_focus(str(tmp_path), datetime(2000, 1, 1, tzinfo=UTC))).items[0]
    assert item.tags == {"ml-team": "growth"}
    assert item.billed_cost == Decimal("999999999999.000001")


def test_paginated_s3_conditional_fetch():
    client = Mock()
    obj = {"ETag": '"abc"', "Key": "billing/data.csv.gz", "LastModified": START}
    client.get_paginator.return_value.paginate.return_value = [
        {},
        {"Contents": [obj, {**obj, "LastModified": START - timedelta(days=1)}]},
    ]
    raw = ",".join(ROW) + "\n" + ",".join(ROW.values()) + "\n"
    client.get_object.return_value = {"Body": io.BytesIO(gzip.compress(raw.encode()))}
    result = norm(read_aws_focus("s3://bucket/billing/", START, client=client))
    assert len(result.items) == 1
    client.get_object.assert_called_once_with(Bucket="bucket", Key=obj["Key"], IfMatch=obj["ETag"])


@pytest.mark.parametrize(
    "kind,category",
    [
        ("regular", "Usage"),
        ("tax", "Tax"),
        ("adjustment", "Adjustment"),
        ("rounding_error", "Adjustment"),
    ],
)
def test_bigquery_dry_run_then_bounded_read(kind, category, capsys):
    client = Mock()
    client.get_table.return_value.schema = [
        SimpleNamespace(name="resource", fields=[SimpleNamespace(name="global_name")])
    ]
    row = dict(
        usage_start_time=ROW["ChargePeriodStart"],
        usage_end_time=ROW["ChargePeriodEnd"],
        cost="1.0000006",
        credits=[{"amount": "-0.0000002"}, {"amount": "-0.2"}],
        currency="USD",
        cost_type=kind,
        project={"id": "proj"},
        billing_account_id="012",
        labels=[{"key": "ML-TEAM", "value": "risk"}],
        service={"description": "Compute"},
        sku={"id": "sku", "description": "VM"},
        usage={"unit": "hour", "amount": "1.25"},
        resource={
            "global_name": "//compute.googleapis.com/projects/proj/zones/z/instances/123",
            "name": "node",
        },
        location={"region": "r"},
    )
    query = Mock()
    query.result.return_value = [{"payload": json.dumps(row)}]
    client.query.side_effect = [SimpleNamespace(total_bytes_processed=321), query]
    end = START + timedelta(days=1)
    df = read_gcp_billing(
        "proj", "dataset", "table", START, until=end, client=client, maximum_bytes_billed=500
    )
    item = normalise_focus_frame(df, Source.GCP_BILLING, "Google Cloud").items[0]
    assert item.resource_id == "gce://proj/z/node" and item.tags == {"ml-team": "risk"}
    assert item.billed_cost == Decimal("1.000001") and item.effective_cost == Decimal("0.800000")
    assert item.charge_category == category and item.sku_id == "sku"
    assert item.sub_account_id == "proj" and item.region_id == "r"
    assert item.consumed_quantity == Decimal("1.25")
    assert "321" in capsys.readouterr().out
    for call, dry in zip(client.query.call_args_list, [True, False], strict=True):
        assert "usage_start_time >= @since AND usage_start_time < @until" in call.args[0]
        config = call.kwargs["job_config"]
        assert config.dry_run is dry
        if not dry:
            assert config.maximum_bytes_billed == 500
        assert [p.value for p in config.query_parameters] == [START, end]


def test_standard_export_and_invalid_identifiers():
    client = Mock()
    client.get_table.return_value.schema = []
    with pytest.raises(ValueError, match="detailed"):
        read_gcp_billing("proj", "dataset", "table", START, client=client)
    with pytest.raises(ValueError, match="identifier"):
        read_gcp_billing("proj", "dataset", "bad`table", START, client=client)
    client.query.assert_not_called()


def test_standard_explicit_non_gke(capsys):
    client = Mock()
    query = Mock()
    query.result.return_value = []
    client.query.side_effect = [SimpleNamespace(total_bytes_processed=0), query]
    assert read_gcp_billing(
        "p",
        "d",
        "t",
        START,
        until=START + timedelta(hours=1),
        client=client,
        track_gke=False,
        maximum_bytes_billed=500,
    ).is_empty()
    client.get_table.assert_not_called()
    assert "estimated bytes" in capsys.readouterr().out


def test_dry_run_failure_cannot_start_read():
    client = Mock()
    client.query.side_effect = RuntimeError("dry run failed")
    with pytest.raises(RuntimeError, match="dry run failed"):
        read_gcp_billing(
            "p",
            "d",
            "t",
            START,
            until=START + timedelta(hours=1),
            client=client,
            track_gke=False,
            maximum_bytes_billed=500,
        )
    assert client.query.call_count == 1


def test_utc_order_and_tag_permutations():
    a = norm(pl.DataFrame([{**ROW, "Tags": {"b": "two", "a": "one"}}])).items[0]
    b = norm(pl.DataFrame([{**ROW, "Tags": {"a": "one", "b": "two"}}])).items[0]
    assert a.row_hash == b.row_hash
    assert a.charge_period_start.tzinfo is UTC


@pytest.mark.parametrize("category", ["refund", "discount", "fee", "regular", "rounding_error"])
def test_canonical_category(category):
    assert norm(pl.DataFrame([{**ROW, "ChargeCategory": category}])).rejected


def test_currency_and_zone():
    row = {**ROW, "ResourceId": "i-abc", "BillingCurrency": "usd"}
    assert "AvailabilityZone" in norm(pl.DataFrame([row])).rejected[0].reason
    item = norm(pl.DataFrame([{**row, "AvailabilityZone": "us-east-1a"}])).items[0]
    assert item.resource_id == "aws:///us-east-1a/i-abc" and item.billing_currency == "USD"


def test_budget():
    client = Mock()
    client.query.return_value.total_bytes_processed = 1025
    with pytest.raises(ValueError, match="maximum_bytes_billed"):
        read_gcp_billing(
            "p",
            "d",
            "t",
            START,
            until=START + timedelta(days=1),
            client=client,
            track_gke=False,
            maximum_bytes_billed=1024,
        )
    assert client.query.call_count == 1


def test_no_cap_no_execution():
    client = Mock()
    client.query.return_value.total_bytes_processed = 1
    with pytest.raises(ValueError, match="maximum_bytes_billed"):
        read_gcp_billing(
            "p", "d", "t", START, until=START + timedelta(days=1), client=client, track_gke=False
        )
    assert client.query.call_count == 1


@pytest.mark.parametrize("resource", ["", "i-unknown", "arn:aws:ec2:us-east-1:001:instance/i-abc"])
def test_unresolved_compute(resource):
    row = {
        **ROW,
        "ResourceId": resource,
        "ServiceName": "Amazon Elastic Compute Cloud",
        "ServiceCategory": "Compute",
    }
    assert norm(pl.DataFrame([row])).rejected
