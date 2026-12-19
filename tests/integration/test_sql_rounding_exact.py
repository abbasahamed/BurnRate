"""BR-REVIEW-007 residual: v_cost_per_1k_requests must equal exact half-even rounding.

The reference is independent of mlcost: Python Decimal with 90 significant digits,
``(amount * 1000 / requests).quantize(0.000001, ROUND_HALF_EVEN)``. Every case goes through the
actual view (facts in allocated_costs, requests in model_usage), as in the Codex 0.1B re-review.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from itertools import product
from typing import Any

import psycopg
import pytest

pytestmark = pytest.mark.integration

DAY = date(2026, 12, 1)
MICRO = Decimal("0.000001")
BIGINT_MAX = 9223372036854775807
API_MONEY_LIMIT = Decimal("1000000000000")  # NUMERIC(18,6): 12 integer digits


def reference(amount: Decimal, requests: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 90
        return (amount * 1000 / requests).quantize(MICRO, rounding=ROUND_HALF_EVEN)


def targeted_cases() -> list[tuple[Decimal, int]]:
    """Codex's stress sample: near-ties around 1e9 USD with 2,001 requests, both signs."""
    cases = []
    for offset in range(4002):
        micro = 10**15 + offset
        if abs((micro * 1000) % 2001 - Decimal("1000.5")) <= 5:
            amount = Decimal(micro) * MICRO
            cases += [(amount, 2001), (-amount, 2001)]
    return cases


GRID_COSTS = [
    "0.000001",
    "0.000003",
    "12.345678",
    "100000.000001",
    "100000000.000001",
    "1000000000.000001",
    "999999999999.999999",
]
GRID_REQUESTS = [100, 101, 999, 1000, 1001, 2000, 2001, 3000, 4001, 10001, 100001, 1000001]
GRID_REQUESTS.append(BIGINT_MAX)


def grid_cases() -> list[tuple[Decimal, int]]:
    """Ordinary and boundary grid; results outside NUMERIC(18,6) are excluded, as by Codex."""
    cases = []
    for cost, requests, sign in product(GRID_COSTS, GRID_REQUESTS, (1, -1)):
        amount = sign * Decimal(cost)
        if abs(reference(amount, requests)) < API_MONEY_LIMIT:
            cases.append((amount, requests))
    return cases


MANDATORY = [
    (Decimal("1000000000.000931"), 2001, "499750124.937997"),
    (Decimal("1000000000.000941"), 2001, "499750124.938001"),
    (Decimal("-1000000000.000931"), 2001, "-499750124.937997"),
    (Decimal("-1000000000.000941"), 2001, "-499750124.938001"),
    (Decimal("0.000001"), 2000, "0.000000"),  # exact tie, even neighbour below
    (Decimal("0.000003"), 2000, "0.000002"),  # exact tie 1.5 micro: rounds to even 2
    (Decimal("-0.000003"), 2000, "-0.000002"),
]


def _run_view(
    conn: psycopg.Connection[Any], cases: list[tuple[Decimal, int]]
) -> dict[str, Decimal | None]:
    row = conn.execute(
        "INSERT INTO engine_runs (days, status) VALUES (ARRAY[%s::date], 'ok') "
        "RETURNING engine_run_id",
        (DAY,),
    ).fetchone()
    assert row is not None
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO allocated_costs (day, model, stage, cost_type, source, method, "
            "amount_usd, engine_run_id) VALUES (%s, %s, 'serve', 'compute_cpu', 'opencost', "
            "'direct', %s, %s)",
            [(DAY, f"c{i}", amount, row[0]) for i, (amount, _) in enumerate(cases)],
        )
        cur.executemany(
            "INSERT INTO model_usage (day, model, requests) VALUES (%s, %s, %s)",
            [(DAY, f"c{i}", requests) for i, (_, requests) in enumerate(cases)],
        )
    return dict(
        conn.execute(
            "SELECT model, cost_per_1k_requests_usd FROM v_cost_per_1k_requests"
        ).fetchall()
    )


def _mismatches(conn: psycopg.Connection[Any], cases: list[tuple[Decimal, int]]) -> list[str]:
    got = _run_view(conn, cases)
    assert len(got) == len(cases)
    return [
        f"{amount} / {requests}: view {got[f'c{i}']} != {reference(amount, requests)}"
        for i, (amount, requests) in enumerate(cases)
        if got[f"c{i}"] != reference(amount, requests)
    ]


def test_007_mandatory_examples_through_the_view(conn: psycopg.Connection[Any]) -> None:
    got = _run_view(conn, [(a, r) for a, r, _ in MANDATORY])
    for i, (amount, requests, expected) in enumerate(MANDATORY):
        value = got[f"c{i}"]
        assert value is not None
        assert str(value) == expected, (amount, requests)
        assert value == reference(amount, requests)


def test_007_codex_targeted_near_ties_have_zero_mismatches(
    conn: psycopg.Connection[Any],
) -> None:
    cases = targeted_cases()
    assert len(cases) == 40
    assert _mismatches(conn, cases) == []


def test_007_codex_grid_has_zero_mismatches(conn: psycopg.Connection[Any]) -> None:
    cases = grid_cases()
    assert len(cases) == 176
    assert _mismatches(conn, cases) == []


def test_007_too_few_or_zero_requests_give_null(conn: psycopg.Connection[Any]) -> None:
    got = _run_view(conn, [(Decimal("5"), 0), (Decimal("5"), 99), (Decimal("5"), 100)])
    assert got == {"c0": None, "c1": None, "c2": Decimal("50.000000")}


@pytest.mark.parametrize(
    ("numerator", "denominator"),
    [
        ("1000000000000000000000000000000.000001", "7"),  # far beyond BIGINT
        ("-1000000000000000000000000000000.000001", "7"),
        ("1", "-3"),
        ("-1", "-3"),
        ("0.0000025", "1"),
        ("5", "-2000000"),
        ("0", "17"),
    ],
)
def test_007_exact_division_helper_matches_reference(
    conn: psycopg.Connection[Any], numerator: str, denominator: str
) -> None:
    row = conn.execute(
        "SELECT mlcost_div_round_half_even(%s::numeric, %s::numeric, 6)",
        (numerator, denominator),
    ).fetchone()
    assert row is not None
    with localcontext() as ctx:
        ctx.prec = 90
        expected = (Decimal(numerator) / Decimal(denominator)).quantize(
            MICRO, rounding=ROUND_HALF_EVEN
        )
    assert row[0] == expected
    assert row[0].as_tuple().exponent == -6
