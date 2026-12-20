"""contracts/schema.sql on a real PostgreSQL 17: idempotent migrations, constraints, views."""

from __future__ import annotations

import threading
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from typer.testing import CliRunner

from mlcost.cli import app
from mlcost.db import (
    connect,
    create_pool,
    load_schema_sql,
    migrate,
    migrate_url,
    recorded_schema_checksum,
    schema_checksum,
)

pytestmark = pytest.mark.integration

TABLES = {
    "schema_meta",
    "ingest_watermarks",
    "k8s_allocations",
    "cost_line_items",
    "ml_runs",
    "model_usage",
    "engine_runs",
    "allocated_costs",
    "unallocated_details",
    "budgets",
}
VIEWS = {
    "v_daily_by_model",
    "v_mtd_by_model",
    "v_experiment_cost",
    "v_cost_per_1k_requests",
    "v_budget_status",
    "v_unallocated_share",
}


def _catalog(conn: psycopg.Connection[Any]) -> dict[str, list[tuple[Any, ...]]]:
    """A snapshot of every object the schema defines, for before/after comparisons."""
    queries = {
        "columns": """SELECT table_name, column_name, data_type, numeric_precision,
                             numeric_scale, is_nullable, column_default
                        FROM information_schema.columns WHERE table_schema = 'public'
                       ORDER BY 1, 2""",
        "constraints": """SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
                            FROM pg_constraint WHERE connamespace = 'public'::regnamespace
                           ORDER BY 1, 2""",
        "indexes": """SELECT tablename, indexname, indexdef FROM pg_indexes
                       WHERE schemaname = 'public' ORDER BY 1, 2""",
        "views": """SELECT viewname, definition FROM pg_views
                     WHERE schemaname = 'public' ORDER BY 1""",
    }
    return {name: conn.execute(query).fetchall() for name, query in queries.items()}


# ----------------------------------------------------------------------------- migration


def test_fresh_migration_creates_every_table_and_view(database_url: str) -> None:
    with connect(database_url) as conn:
        result = migrate(conn)
        assert result.previous_checksum is None
        assert result.changed
        assert result.checksum == schema_checksum(load_schema_sql())
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
            )
        }
        views = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.views WHERE table_schema = 'public'"
            )
        }
        assert tables == TABLES
        assert views == VIEWS
        assert recorded_schema_checksum(conn) == result.checksum


def test_migration_is_idempotent(database_url: str) -> None:
    with connect(database_url) as conn:
        first = migrate(conn)
        before = _catalog(conn)
        conn.commit()
        second = migrate(conn)
        third = migrate(conn)
        after = _catalog(conn)
        conn.commit()
    assert second.previous_checksum == first.checksum
    assert not second.changed and not third.changed
    assert before == after
    meta_rows = psycopg.connect(database_url).execute("SELECT count(*) FROM schema_meta")
    assert meta_rows.fetchone() == (1,)


def test_remigration_keeps_existing_data(database_url: str) -> None:
    with connect(database_url) as conn:
        migrate(conn)
        conn.execute("INSERT INTO model_usage (day, model, requests) VALUES ('2026-12-01', 'm', 5)")
        conn.commit()
        migrate(conn)
        assert conn.execute("SELECT requests FROM model_usage").fetchone() == (5,)


def test_concurrent_migrations_are_serialised(database_url: str) -> None:
    errors: list[BaseException] = []
    results = []

    def worker() -> None:
        try:
            results.append(migrate_url(database_url))
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    assert len(results) == 6
    assert sum(r.previous_checksum is None for r in results) == 1  # exactly one created it


def test_migrate_refuses_to_run_inside_an_open_transaction(database_url: str) -> None:
    with connect(database_url) as conn:
        conn.execute("SELECT 1")  # opens an implicit transaction
        with pytest.raises(RuntimeError, match="no open transaction"):
            migrate(conn)


def test_connections_and_pools_are_pinned_to_utc(database_url: str) -> None:
    with connect(database_url) as conn:
        assert conn.execute("SHOW TimeZone").fetchone() == ("UTC",)
    pool = create_pool(database_url, min_size=1, max_size=2)
    try:
        with pool.connection() as pooled:
            assert pooled.execute("SHOW TimeZone").fetchone() == ("UTC",)
    finally:
        pool.close()


def test_cli_migrate_end_to_end(
    database_url: str, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MLCOST_DATABASE_URL", database_url)
    runner = CliRunner()
    first = runner.invoke(app, ["migrate"])
    assert first.exit_code == 0, first.output
    assert "schema applied" in first.output
    second = runner.invoke(app, ["migrate"])
    assert second.exit_code == 0, second.output
    assert "already up to date" in second.output


# ----------------------------------------------------------------------------- constraints


def _engine_run(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute(
        "INSERT INTO engine_runs (days, status) VALUES (ARRAY[CURRENT_DATE], 'ok') "
        "RETURNING engine_run_id"
    ).fetchone()
    assert row is not None
    return int(row[0])


ALLOCATED_INSERT = """
INSERT INTO allocated_costs
    (day, model, experiment, team, stage, env, cost_type, source, method, reason,
     amount_usd, engine_run_id)
VALUES (%(day)s, %(model)s, %(experiment)s, %(team)s, %(stage)s, %(env)s, %(cost_type)s,
        %(source)s, %(method)s, %(reason)s, %(amount_usd)s, %(engine_run_id)s)
"""


def _alloc(engine_run_id: int, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "day": date(2026, 12, 1),
        "model": "churn-predictor",
        "experiment": "churn-xgb-v3",
        "team": "growth",
        "stage": "train",
        "env": "",
        "cost_type": "compute_cpu",
        "source": "opencost",
        "method": "direct",
        "reason": "",
        "amount_usd": Decimal("1.000000"),
        "engine_run_id": engine_run_id,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"model": "__unallocated__", "method": "none"}, "allocated_costs_row_kind_chk"),
        ({"reason": "missing_label"}, "allocated_costs_row_kind_chk"),
        ({"method": "proportional", "cost_type": "shared"}, "allocated_costs_row_kind_chk"),
        ({"method": "none"}, "allocated_costs_row_kind_chk"),
        ({"model": "Churn"}, "allocated_costs_model_chk"),
        ({"stage": "training"}, "allocated_costs_stage_chk"),
        ({"env": "production"}, "allocated_costs_env_chk"),
        ({"cost_type": "gpu"}, "allocated_costs_cost_type_chk"),
        ({"source": "mlflow"}, "allocated_costs_source_chk"),
    ],
)
def test_allocated_costs_rejects_invalid_rows(
    conn: psycopg.Connection[Any], overrides: dict[str, Any], constraint: str
) -> None:
    run_id = _engine_run(conn)
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        conn.execute(ALLOCATED_INSERT, _alloc(run_id, **overrides))
    assert excinfo.value.diag.constraint_name == constraint


def test_allocated_costs_needs_a_real_engine_run(conn: psycopg.Connection[Any]) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(ALLOCATED_INSERT, _alloc(999_999))


def test_numeric_columns_round_silently_so_models_must_guard_precision(
    conn: psycopg.Connection[Any],
) -> None:
    """PostgreSQL rounds a 7th decimal instead of rejecting it, which is why the Pydantic Money
    type refuses inexact values before they ever reach the database."""
    run_id = _engine_run(conn)
    conn.execute(ALLOCATED_INSERT, _alloc(run_id, amount_usd=Decimal("0.1234565")))
    stored = conn.execute("SELECT amount_usd FROM allocated_costs").fetchone()
    assert stored == (Decimal("0.123457"),)  # half away from zero, not half even
    assert isinstance(stored[0], Decimal)


LINE_ITEM_INSERT = """
INSERT INTO cost_line_items
    (source, charge_period_start, charge_period_end, charge_category, billed_cost,
     effective_cost, billing_currency, provider, service_name, resource_id, row_hash)
VALUES (%(source)s, %(start)s, %(end)s, %(category)s, %(billed)s, %(effective)s,
        %(currency)s, 'Synthetic', 'Amazon Elastic Compute Cloud', %(resource_id)s, %(hash)s)
ON CONFLICT (source, row_hash) DO NOTHING
"""


def _line(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "source": "synthetic",
        "start": "2026-12-01T23:00:00+00:00",
        "end": "2026-12-02T00:00:00+00:00",
        "category": "Usage",
        "billed": Decimal("0.192000"),
        "effective": Decimal("0.124800"),
        "currency": "USD",
        "resource_id": "kind://mlcost-worker",
        "hash": "b" * 64,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"category": "usage"}, "cost_line_items_charge_category_chk"),
        ({"currency": "usd"}, "cost_line_items_billing_currency_chk"),
        ({"end": "2026-12-01T22:00:00+00:00"}, "cost_line_items_period_chk"),
        ({"source": "opencost"}, "cost_line_items_source_chk"),
        ({"hash": "short"}, "cost_line_items_row_hash_chk"),
    ],
)
def test_cost_line_items_rejects_invalid_rows(
    conn: psycopg.Connection[Any], overrides: dict[str, Any], constraint: str
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        conn.execute(LINE_ITEM_INSERT, _line(**overrides))
    assert excinfo.value.diag.constraint_name == constraint


def test_reingesting_the_same_row_is_a_no_op(conn: psycopg.Connection[Any]) -> None:
    for _ in range(3):
        conn.execute(LINE_ITEM_INSERT, _line())
    assert conn.execute("SELECT count(*) FROM cost_line_items").fetchone() == (1,)


UTC_DAY_COUNT = (
    "SELECT count(*) FROM cost_line_items WHERE (charge_period_start AT TIME ZONE 'UTC')::date = %s"
)


def test_utc_day_filter_ignores_the_session_time_zone(conn: psycopg.Connection[Any]) -> None:
    conn.execute(LINE_ITEM_INSERT, _line())  # 23:00 UTC on 1 Dec = 04:30 IST on 2 Dec
    conn.execute("SET TIME ZONE 'Asia/Kolkata'")
    assert conn.execute(UTC_DAY_COUNT, (date(2026, 12, 1),)).fetchone() == (1,)
    assert conn.execute(UTC_DAY_COUNT, (date(2026, 12, 2),)).fetchone() == (0,)


def test_utc_day_index_is_usable(conn: psycopg.Connection[Any]) -> None:
    conn.execute("SET enable_seqscan = off")
    plan = conn.execute(
        "EXPLAIN SELECT count(*) FROM cost_line_items "
        "WHERE (charge_period_start AT TIME ZONE 'UTC')::date = DATE '2026-12-01'"
    ).fetchall()
    assert "cost_line_items_utc_day_idx" in "\n".join(row[0] for row in plan)


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        (("t", "total", "everything", 1, "{50}", "{}"), "budgets_total_scope_chk"),
        (("t", "team", "growth", 0, "{50}", "{}"), "budgets_amount_chk"),
        (("t", "team", "growth", 1, "{0}", "{}"), "budgets_thresholds_chk"),
        (("t", "team", "growth", 1, "{}", "{}"), "budgets_thresholds_chk"),
        (("t", "team", "growth", 1, "{50}", "{pager}"), "budgets_channels_chk"),
        (("t", "org", "growth", 1, "{50}", "{}"), "budgets_scope_type_chk"),
    ],
)
def test_budgets_rejects_invalid_rows(
    conn: psycopg.Connection[Any], values: tuple[object, ...], constraint: str
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        conn.execute(BUDGET_INSERT, values)
    assert excinfo.value.diag.constraint_name == constraint


BUDGET_INSERT = (
    "INSERT INTO budgets (id, scope_type, scope_value, amount_usd, thresholds, channels) "
    "VALUES (%s, %s, %s, %s, %s::int[], %s::text[])"
)


# ----------------------------------------------------------------------------- views


@pytest.fixture
def seeded(conn: psycopg.Connection[Any]) -> dict[str, date]:
    """A small, hand-computed dataset in the current UTC month."""
    row = conn.execute(
        "SELECT (now() AT TIME ZONE 'UTC')::date, "
        "date_trunc('month', now() AT TIME ZONE 'UTC')::date"
    ).fetchone()
    assert row is not None
    today, month_start = row
    last_month = (month_start - timedelta(days=1)).replace(day=1)
    run_id = _engine_run(conn)

    def add(**kw: Any) -> None:
        conn.execute(ALLOCATED_INSERT, _alloc(run_id, day=today, **kw))

    # churn-predictor (growth): train 10.00 direct, serve 3.00 direct + 1.00 spread = 14.00
    add(amount_usd=Decimal("10"))
    add(experiment="", stage="serve", amount_usd=Decimal("3"))
    add(
        experiment="",
        stage="serve",
        cost_type="shared",
        method="proportional",
        amount_usd=Decimal("1"),
    )
    # fraud-detector (risk): train 4.50 memory, serve 0.25
    add(
        model="fraud-detector",
        experiment="fraud-v1",
        team="risk",
        cost_type="memory",
        amount_usd=Decimal("4.5"),
    )
    add(
        model="fraud-detector",
        experiment="",
        team="risk",
        stage="serve",
        amount_usd=Decimal("0.25"),
    )
    # tax kept as shared, and unlabelled pod cost
    add(
        model="__shared__",
        experiment="",
        team="",
        stage="",
        cost_type="other",
        source="synthetic",
        method="none",
        amount_usd=Decimal("0.5"),
    )
    add(
        model="__unallocated__",
        experiment="",
        team="",
        stage="",
        method="none",
        reason="missing_label",
        amount_usd=Decimal("2"),
    )
    # a row from last month, which must stay out of month-to-date views
    conn.execute(ALLOCATED_INSERT, _alloc(run_id, day=last_month, amount_usd=Decimal("100")))

    conn.execute(
        "INSERT INTO unallocated_details (day, reason, source, namespace, resource, "
        "amount_usd, engine_run_id) VALUES (%s, 'missing_label', 'opencost', 'ml-sandbox', "
        "'unlabelled-job', 2, %s)",
        (today, run_id),
    )
    conn.execute(
        "INSERT INTO model_usage (day, model, requests) VALUES (%s, 'churn-predictor', 4000), "
        "(%s, 'fraud-detector', 50)",
        (today, today),
    )
    conn.execute(
        """INSERT INTO ml_runs (run_id, experiment_id, experiment_name, model, team, status,
                                start_time, end_time, metrics) VALUES
           ('r1', '1', 'churn-xgb-v3', 'churn-predictor', 'growth', 'FINISHED',
            '2026-12-01T00:00:00Z', '2026-12-01T01:00:00Z', '{"val_auc": 0.88}'),
           ('r2', '1', 'churn-xgb-v3', 'churn-predictor', 'growth', 'FINISHED',
            '2026-12-01T02:00:00Z', '2026-12-01T03:30:00Z', '{"val_auc": 0.91}')"""
    )
    conn.execute(
        """INSERT INTO budgets (id, scope_type, scope_value, amount_usd, thresholds) VALUES
           ('growth-team', 'team', 'growth', 250, '{50,80,100}'),
           ('churn-predictor', 'model', 'churn-predictor', 120, '{10,50,100}'),
           ('total', 'total', 'all', 600, '{50,80,100}')"""
    )
    return {"today": today, "month_start": month_start, "last_month": last_month}


def test_v_daily_by_model(conn: psycopg.Connection[Any], seeded: dict[str, date]) -> None:
    total = conn.execute(
        "SELECT sum(amount_usd) FROM v_daily_by_model WHERE day = %s", (seeded["today"],)
    ).fetchone()
    assert total == (Decimal("21.250000"),)
    old = conn.execute(
        "SELECT sum(amount_usd) FROM v_daily_by_model WHERE day = %s", (seeded["last_month"],)
    ).fetchone()
    assert old == (Decimal("100.000000"),)


def test_v_mtd_by_model(conn: psycopg.Connection[Any], seeded: dict[str, date]) -> None:
    rows = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT model, amount_usd, direct_usd, shared_usd, last_day, month_start "
            "FROM v_mtd_by_model"
        )
    }
    assert rows["churn-predictor"] == (
        Decimal("14.000000"),
        Decimal("13.000000"),
        Decimal("1.000000"),
        seeded["today"],
        seeded["month_start"],
    )  # last month's 100.00 is excluded
    assert rows["fraud-detector"][0] == Decimal("4.750000")
    assert rows["__unallocated__"][0] == Decimal("2.000000")


def test_v_experiment_cost(conn: psycopg.Connection[Any], seeded: dict[str, date]) -> None:
    rows = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT experiment, cost_usd, run_count, latest_run_id, latest_metrics, "
            "duration_seconds FROM v_experiment_cost"
        )
    }
    assert set(rows) == {"churn-xgb-v3", "fraud-v1"}
    cost, runs, latest, metrics, duration = rows["churn-xgb-v3"]
    assert cost == Decimal("110.000000")  # all-time: 10 this month + 100 last month
    assert (runs, latest, metrics) == (2, "r2", {"val_auc": 0.91})
    assert duration == Decimal("12600")  # 00:00 -> 03:30
    assert rows["fraud-v1"][1:4] == (0, None, {})


def test_v_cost_per_1k_requests(conn: psycopg.Connection[Any], seeded: dict[str, date]) -> None:
    rows = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT model, serve_cost_usd, requests, cost_per_1k_requests_usd "
            "FROM v_cost_per_1k_requests WHERE day = %s",
            (seeded["today"],),
        )
    }
    # serve cost includes the spread shared row: (3 + 1) / 4000 * 1000 = 1.000000
    assert rows["churn-predictor"] == (Decimal("4.000000"), 4000, Decimal("1.000000"))
    # fewer than 100 requests: no unit cost
    assert rows["fraud-detector"] == (Decimal("0.250000"), 50, None)


def test_v_budget_status(conn: psycopg.Connection[Any], seeded: dict[str, date]) -> None:
    rows = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT budget_id, spent_usd, pct_spent, breached_thresholds, period_start, "
            "period_end FROM v_budget_status"
        )
    }
    month_start = seeded["month_start"]
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    assert rows["churn-predictor"] == (
        Decimal("14.000000"),
        Decimal("11.67"),
        [10],
        month_start,
        next_month - timedelta(days=1),
    )
    assert rows["growth-team"][:3] == (Decimal("14.000000"), Decimal("5.60"), [])
    assert rows["total"][:3] == (Decimal("21.250000"), Decimal("3.54"), [])


def test_v_unallocated_share(conn: psycopg.Connection[Any], seeded: dict[str, date]) -> None:
    row = conn.execute(
        "SELECT total_usd, unallocated_usd, shared_usd, unallocated_ratio "
        "FROM v_unallocated_share WHERE day = %s",
        (seeded["today"],),
    ).fetchone()
    assert row == (
        Decimal("21.250000"),
        Decimal("2.000000"),
        Decimal("0.500000"),
        Decimal("0.094118"),  # 2 / 21.25
    )


def test_unallocated_details_reconcile_with_allocated_costs(
    conn: psycopg.Connection[Any], seeded: dict[str, date]
) -> None:
    detail = conn.execute("SELECT sum(amount_usd) FROM unallocated_details").fetchone()
    alloc = conn.execute(
        "SELECT sum(amount_usd) FROM allocated_costs WHERE model = '__unallocated__'"
    ).fetchone()
    assert detail == alloc


def test_views_return_decimals_never_floats(
    conn: psycopg.Connection[Any], seeded: dict[str, date]
) -> None:
    for view, column in [
        ("v_daily_by_model", "amount_usd"),
        ("v_mtd_by_model", "amount_usd"),
        ("v_experiment_cost", "cost_usd"),
        ("v_cost_per_1k_requests", "cost_per_1k_requests_usd"),
        ("v_budget_status", "spent_usd"),
        ("v_unallocated_share", "unallocated_ratio"),
    ]:
        values = [
            r[0]
            for r in conn.execute(
                sql.SQL("SELECT {} FROM {}").format(sql.Identifier(column), sql.Identifier(view))
            )
            if r[0] is not None
        ]
        assert values, view
        assert all(isinstance(v, Decimal) for v in values), view
