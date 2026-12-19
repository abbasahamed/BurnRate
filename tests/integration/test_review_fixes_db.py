"""PostgreSQL regression tests for the task 0.1 independent review (BR-REVIEW-NNN)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
import pytest

pytestmark = pytest.mark.integration

DAY = date(2026, 12, 1)


def _engine_run(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute(
        "INSERT INTO engine_runs (days, status) VALUES (ARRAY[CURRENT_DATE], 'ok') "
        "RETURNING engine_run_id"
    ).fetchone()
    assert row is not None
    return int(row[0])


# --------------------------------------------------------------------------- BR-REVIEW-002

IDLE_UPSERT = """
INSERT INTO k8s_allocations (day, cluster, namespace, pod, node, cpu_cost)
VALUES (%s, 'kind-mlcost', '__idle__', '__idle__', %s, %s)
ON CONFLICT (day, cluster, namespace, pod, node) DO UPDATE SET cpu_cost = EXCLUDED.cpu_cost
"""


def test_002_idle_rows_of_two_nodes_coexist_and_reingest_in_place(
    conn: psycopg.Connection[Any],
) -> None:
    conn.execute(IDLE_UPSERT, (DAY, "mlcost-worker", Decimal("1.5")))
    conn.execute(IDLE_UPSERT, (DAY, "mlcost-worker2", Decimal("2.5")))
    conn.execute(IDLE_UPSERT, (DAY, "mlcost-worker", Decimal("1.75")))  # re-ingest
    rows = conn.execute("SELECT node, cpu_cost FROM k8s_allocations ORDER BY node").fetchall()
    assert rows == [("mlcost-worker", Decimal("1.750000")), ("mlcost-worker2", Decimal("2.5"))]


def test_002_node_defaults_to_empty_not_null(conn: psycopg.Connection[Any]) -> None:
    conn.execute(
        "INSERT INTO k8s_allocations (day, cluster, namespace, pod) "
        "VALUES (%s, 'kind-mlcost', 'ml-train', 'trainer')",
        (DAY,),
    )
    assert conn.execute("SELECT node FROM k8s_allocations").fetchone() == ("",)


# --------------------------------------------------------------------------- BR-REVIEW-004


def test_004_zero_duration_billing_row_is_rejected(conn: psycopg.Connection[Any]) -> None:
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        conn.execute(
            "INSERT INTO cost_line_items (source, charge_period_start, charge_period_end, "
            "charge_category, billed_cost, effective_cost, provider, service_name, row_hash) "
            "VALUES ('synthetic', '2026-12-01T05:00:00Z', '2026-12-01T05:00:00Z', 'Usage', "
            "5, 5, 'Synthetic', 'EC2', %s)",
            ("c" * 64,),
        )
    assert excinfo.value.diag.constraint_name == "cost_line_items_period_chk"


# --------------------------------------------------------------------------- BR-REVIEW-007


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.0000005", "0.000000"),
        ("0.0000015", "0.000002"),
        ("0.0000025", "0.000002"),
        ("-0.0000005", "0.000000"),
        ("-0.0000015", "-0.000002"),
        ("0.00000051", "0.000001"),
        ("1.2345674999", "1.234567"),
        ("7", "7.000000"),
    ],
)
def test_007_sql_rounding_is_half_even_like_to_money(
    conn: psycopg.Connection[Any], value: str, expected: str
) -> None:
    from mlcost.models import to_money

    row = conn.execute("SELECT mlcost_round_half_even(%s::numeric, 6)", (value,)).fetchone()
    assert row is not None
    assert row[0] == Decimal(expected) == to_money(value)
    assert row[0].as_tuple().exponent == -6  # always 6 places, like NUMERIC(18,6)


def test_007_cost_per_1k_requests_uses_half_even(conn: psycopg.Connection[Any]) -> None:
    run_id = _engine_run(conn)
    conn.execute(
        "INSERT INTO allocated_costs (day, model, stage, cost_type, source, method, amount_usd, "
        "engine_run_id) VALUES (%s, 'm', 'serve', 'compute_cpu', 'opencost', 'direct', "
        "0.000001, %s)",
        (DAY, run_id),
    )
    conn.execute("INSERT INTO model_usage (day, model, requests) VALUES (%s, 'm', 2000)", (DAY,))
    row = conn.execute("SELECT cost_per_1k_requests_usd FROM v_cost_per_1k_requests").fetchone()
    assert row == (Decimal("0.000000"),)  # 0.0000005 rounds to even, as in Python


# --------------------------------------------------------------------------- BR-REVIEW-011


def test_011_experiment_runs_are_matched_per_model(conn: psycopg.Connection[Any]) -> None:
    run_id = _engine_run(conn)
    conn.execute(
        "INSERT INTO allocated_costs (day, model, experiment, cost_type, source, method, "
        "amount_usd, engine_run_id) VALUES (%s, 'a', 'e', 'compute_cpu', 'opencost', 'direct', "
        "5, %s)",
        (DAY, run_id),
    )
    conn.execute(
        """INSERT INTO ml_runs (run_id, experiment_id, experiment_name, model, start_time,
                                end_time) VALUES
           ('ra', '1', 'e', 'a', '2026-12-01T00:00:00Z', '2026-12-01T01:00:00Z'),
           ('rb', '2', 'e', 'b', '2026-12-01T02:00:00Z', '2026-12-01T03:00:00Z'),
           ('rx', '3', 'e', NULL, '2026-12-01T04:00:00Z', '2026-12-01T05:00:00Z')"""
    )
    rows = conn.execute(
        "SELECT model, cost_usd, run_count, latest_run_id FROM v_experiment_cost"
    ).fetchall()
    assert rows == [("a", Decimal("5.000000"), 1, "ra")]


# --------------------------------------------------------------------------- BR-REVIEW-015


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        (("Bad_ID", "team", "growth", "{50}"), "budgets_id_chk"),
        (("t", "team", "Growth Team", "{50}"), "budgets_scope_value_chk"),
        (("t", "team", "growth", "{50,NULL,50}"), "budgets_thresholds_chk"),
    ],
)
def test_015_budgets_reject_rows_the_python_model_cannot_represent(
    conn: psycopg.Connection[Any], values: tuple[str, ...], constraint: str
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        conn.execute(
            "INSERT INTO budgets (id, scope_type, scope_value, amount_usd, thresholds) "
            "VALUES (%s, %s, %s, 1, %s::int[])",
            values,
        )
    assert excinfo.value.diag.constraint_name == constraint
