"""Monetary precision: Decimal only, exact 6 places, explicit rounding, no float leaks."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from factories import make_allocated_cost, make_budget, make_cost_line_item, make_k8s_allocation
from mlcost.models import AllocatedCost, to_display_amount, to_money


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.0000005", "0.000000"),  # half to even: rounds down to the even digit 0
        ("0.0000015", "0.000002"),  # half to even: rounds up to the even digit 2
        ("0.0000025", "0.000002"),
        ("-0.0000025", "-0.000002"),
        ("12.3456789", "12.345679"),
        (7, "7.000000"),
        (Decimal("1E+3"), "1000.000000"),
    ],
)
def test_to_money_uses_bankers_rounding(raw: object, expected: str) -> None:
    result = to_money(raw)  # type: ignore[arg-type]
    assert result == Decimal(expected)
    assert str(result) == expected


def test_to_money_converts_floats_through_repr_not_binary_value() -> None:
    # Decimal(0.1) would be 0.1000000000000000055511151231257827...
    assert to_money(0.1) == Decimal("0.100000")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "NaN", "-Infinity", "abc", True])
def test_to_money_rejects_non_amounts(bad: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        to_money(bad)  # type: ignore[arg-type]


def test_money_field_accepts_exact_values_and_canonicalises_to_six_places() -> None:
    assert make_allocated_cost(amount_usd=Decimal("1.5")).amount_usd == Decimal("1.500000")
    assert str(make_allocated_cost(amount_usd="2").amount_usd) == "2.000000"
    # Trailing zeros beyond 6 places do not change the value, so they are accepted.
    assert make_allocated_cost(amount_usd="0.1234560").amount_usd == Decimal("0.123456")


def test_money_field_never_rounds_silently() -> None:
    with pytest.raises(ValidationError, match="more than 6 decimal places"):
        make_allocated_cost(amount_usd="0.1234567")


def test_money_field_rejects_results_of_float_arithmetic() -> None:
    with pytest.raises(ValidationError, match="float is not accepted"):
        make_allocated_cost(amount_usd=0.1 + 0.2)  # 0.30000000000000004


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, None, [1], "1,5"])
def test_money_field_rejects_non_numeric_input(bad: object) -> None:
    with pytest.raises(ValidationError):
        make_allocated_cost(amount_usd=bad)


def test_money_field_enforces_numeric_18_6_range() -> None:
    assert make_allocated_cost(amount_usd="999999999999.999999").amount_usd > 0
    with pytest.raises(ValidationError, match="exceeds 12 integer digits"):
        make_allocated_cost(amount_usd="1000000000000")


def test_money_may_be_negative_for_credits() -> None:
    row = make_allocated_cost(
        model="__shared__", method="none", cost_type="other", amount_usd="-3.25"
    )
    assert row.amount_usd == Decimal("-3.250000")


def test_decimal_sums_are_exact_where_float_sums_drift() -> None:
    rows = [make_allocated_cost(amount_usd="0.1") for _ in range(10)]
    assert sum((r.amount_usd for r in rows), Decimal(0)) == Decimal("1.000000")
    assert 0.1 + 0.2 != 0.3  # the float behaviour this design keeps out of money


def test_python_dump_keeps_decimal_and_json_dump_is_a_fixed_point_string() -> None:
    row = make_allocated_cost(amount_usd=Decimal("1E+3"))
    assert isinstance(row.model_dump()["amount_usd"], Decimal)
    payload = json.loads(row.model_dump_json())
    assert payload["amount_usd"] == "1000.000000"
    assert isinstance(payload["amount_usd"], str)


def test_json_round_trip_preserves_the_exact_amount() -> None:
    row = make_allocated_cost(amount_usd="0.000001")
    assert AllocatedCost.model_validate_json(row.model_dump_json()) == row


def test_every_money_column_of_a_line_item_is_checked() -> None:
    for field in ("billed_cost", "effective_cost", "list_cost"):
        with pytest.raises(ValidationError):
            make_cost_line_item(**{field: "1.0000001"})


@pytest.mark.parametrize(
    ("usd", "rate", "expected"),
    [
        ("1.234567", "84", "103.70"),  # 103.703628
        ("0.125000", "1", "0.12"),  # half to even
        ("0.135000", "1", "0.14"),
        ("-2.000000", "84.5", "-169.00"),
    ],
)
def test_display_amount_is_two_places_half_even(usd: str, rate: str, expected: str) -> None:
    assert str(to_display_amount(Decimal(usd), Decimal(rate))) == expected


def test_budget_amounts_are_positive_with_at_most_two_places() -> None:
    assert make_budget(amount_usd="120.5").amount_usd == Decimal("120.50")
    with pytest.raises(ValidationError, match="more than 2 decimal places"):
        make_budget(amount_usd="120.505")
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            make_budget(amount_usd=bad)


def test_money_defaults_are_canonical_six_place_values() -> None:
    alloc = make_k8s_allocation()
    assert str(alloc.cpu_cost) == "0.000000"
    assert alloc.model_dump(mode="json")["total_cost"] == "0.000000"


@pytest.mark.parametrize("huge", ["1E+40", "-1E+13", 10**30, 1e300])
def test_huge_values_are_validation_errors_not_decimal_exceptions(huge: object) -> None:
    # Money fields refuse every float before looking at its size (BR-REVIEW-005).
    expected = "float is not accepted" if isinstance(huge, float) else "integer digits"
    with pytest.raises(ValidationError, match=expected):
        make_allocated_cost(amount_usd=huge)
    with pytest.raises(ValueError, match="integer digits"):
        to_money(huge)  # type: ignore[arg-type]


def test_zero_and_negative_zero_are_valid() -> None:
    assert make_allocated_cost(amount_usd="0").amount_usd == Decimal("0.000000")
    assert make_allocated_cost(amount_usd="-0.0").amount_usd == Decimal("0")
