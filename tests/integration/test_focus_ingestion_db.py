"""Real PostgreSQL transactions, synthetic files, no cloud connections."""

import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest

from mlcost.collectors import focus_store
from mlcost.collectors.focus import FocusCollector
from mlcost.models import Source

pytestmark = pytest.mark.integration
START = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)


def bill(cost="2", start=START, end=START + 2 * DAY):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "ChargePeriodStart",
            "ChargePeriodEnd",
            "BilledCost",
            "EffectiveCost",
            "ChargeCategory",
            "ProviderName",
            "ServiceName",
            "Tags",
        ]
    )
    writer.writerow(
        [start, end, cost, cost, "Usage", "AWS", "Compute", '{"user:ML-MODEL":"sample"}']
    )
    return buf.getvalue()


def amounts(conn):
    return [
        r[0] for r in conn.execute("SELECT billed_cost FROM cost_line_items ORDER BY billed_cost")
    ]


def mark(conn):
    return conn.execute("SELECT last_success_at,cursor FROM ingest_watermarks").fetchone()


def test_replacement_replay_and_rollback(tmp_path, database_url, conn, monkeypatch):
    a = tmp_path / "part-a.csv"
    a.write_text(bill())
    (tmp_path / "part-b.csv").write_text(bill("3"))
    collector = FocusCollector(Source.AWS_FOCUS, database_url, uri=str(tmp_path))
    result = collector.collect(START, START + DAY)
    assert result.rows_written == 2 and result.days_touched == {START.date(), (START + DAY).date()}
    replay = collector.collect(START, START + DAY)
    assert replay.rows_written == 0 and not replay.days_touched
    assert amounts(conn) == [2, 3]
    original = mark(conn)
    a.write_text(bill("bad"))
    with pytest.raises(RuntimeError, match="rejected"):
        collector.collect(START, START + DAY)
    assert collector.rejected and mark(conn) == original and amounts(conn) == [2, 3]
    a.write_text(bill("4.000001", START, START + DAY))
    real = focus_store.advance

    def fail(*args):
        real(*args)
        raise RuntimeError("post-watermark failure")

    with monkeypatch.context() as patch:
        patch.setattr(focus_store, "advance", fail)
        with pytest.raises(RuntimeError, match="collection failed"):
            collector.collect(START, START + DAY)
    assert amounts(conn) == [2, 3] and mark(conn) == original
    changed = collector.collect(START + 3 * DAY, START + 4 * DAY)
    assert changed.rows_written == 1 and changed.days_touched == result.days_touched
    assert amounts(conn) == [3, Decimal("4.000001")]
    assert conn.execute("SELECT tags FROM cost_line_items LIMIT 1").fetchone()[0] == {
        "ml-model": "sample"
    }


def test_s3_changed_etag_and_overlapping_parts(conn, database_url):
    client = Mock()
    collector = FocusCollector(
        Source.AWS_FOCUS, database_url, uri="s3://bucket/export/", client=client
    )
    objects = [
        dict(Key="export/a.csv", ETag="old", LastModified=START - DAY),
        dict(Key="export/b.csv", ETag="same", LastModified=START - DAY),
    ]
    client.get_paginator.return_value.paginate.return_value = [{"Contents": objects}]
    client.get_object.side_effect = lambda **kw: {
        "Body": io.BytesIO(bill("5" if kw["IfMatch"] == "new" else "2").encode())
    }
    assert collector.collect(START, START + DAY).rows_written == 1
    assert collector.collect(START, START + DAY).rows_written == 0
    assert client.get_object.call_count == 2
    objects[0]["ETag"] = "new"
    assert collector.collect(START, START + DAY).rows_written == 1
    assert client.get_object.call_count == 3
    assert amounts(conn) == [2, 5]
    assert mark(conn)[1]["objects"]["s3://bucket/export/a.csv"]["etag"] == "new"
    objects.pop()
    assert collector.collect(START, START + DAY).rows_written == 0
    assert amounts(conn) == [5]
    objects.clear()
    with pytest.raises(RuntimeError, match="collection failed"):
        collector.collect(START, START + DAY)
    assert amounts(conn) == [5]


def test_disjoint_windows_and_backfill(conn, database_url, tmp_path):
    for i in range(3):
        (tmp_path / f"{i}.csv").write_text(bill(str(i), START + DAY * i, START + DAY * (i + 1)))
    reader = FocusCollector(Source.AWS_FOCUS, database_url, uri=str(tmp_path))
    for i in (2, 0, 1):
        day = START + i * DAY
        result = reader.collect(day, day + DAY)
        assert result.days_touched == {day.date()} and result.rows_written == 1
    assert amounts(conn) == [0, 1, 2]


def test_gcp_replay_and_backfill(conn, database_url, monkeypatch):
    from mlcost.collectors import focus_gcp
    from mlcost.collectors.focus import object_frame

    def reader(project, dataset, table, since, *, until, **options):
        return object_frame(
            [
                focus_gcp.map_billing_row(
                    {
                        "usage_start_time": since,
                        "usage_end_time": until,
                        "cost": "3.0000005",
                        "credits": [{"amount": "-0.2"}],
                        "cost_type": "regular",
                        "service": {"description": "Compute"},
                        "currency": "USD",
                    }
                )
            ]
        )

    monkeypatch.setattr(focus_gcp, "read_gcp_billing", reader)
    reader_gcp = FocusCollector(
        Source.GCP_BILLING, database_url, project="p", dataset="d", table="t"
    )
    assert reader_gcp.collect(START, START + DAY).rows_written == 1
    original = mark(conn)
    assert reader_gcp.collect(START, START + DAY).rows_written == 0
    assert reader_gcp.collect(START - DAY, START).rows_written == 1
    assert original == mark(conn)
    assert conn.execute("SELECT sum(effective_cost) FROM cost_line_items").fetchone()[0] == Decimal(
        "5.6"
    )


def test_empty_object_does_not_erase_history(conn, database_url, tmp_path):
    path = tmp_path / "bill.csv"
    path.write_text(bill())
    reader = FocusCollector(Source.AWS_FOCUS, database_url, uri=str(path))
    reader.collect(START, START + DAY)
    old = mark(conn)
    path.write_text(bill().splitlines()[0] + "\n")
    with pytest.raises(RuntimeError) as error:
        reader.collect(START, START + DAY)
    assert amounts(conn) == [2] and old == mark(conn)
    if hasattr(error.value, "partial"):
        assert error.value.partial.rows_written == 0
