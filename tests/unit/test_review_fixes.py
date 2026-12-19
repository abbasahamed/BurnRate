"""Regression tests for the task 0.1 independent review (reports are local; IDs BR-REVIEW-NNN).

Each test reproduces a confirmed finding and must keep passing once it is fixed.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import get_type_hints

import pytest
import yaml
from pydantic import TypeAdapter, ValidationError
from typer.testing import CliRunner

from factories import REPO_ROOT, make_allocated_cost, make_cost_line_item, make_k8s_allocation
from mlcost.cli import app
from mlcost.config import EngineConfig, load_config
from mlcost.models import CostRow, Money, to_money

runner = CliRunner()
CANARY = "FAKECANARY-7f3a"


# --------------------------------------------------------------------------- BR-REVIEW-001


def _migrate_output(*args: str) -> str:
    result = runner.invoke(app, ["migrate", *args])
    assert result.exit_code == 2
    assert "Traceback" not in result.output
    return result.output


def test_001_missing_database_url_does_not_echo_the_admin_token(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MLCOST_ADMIN_TOKEN", CANARY)
    output = _migrate_output()
    assert CANARY not in output
    assert "database_url" in output  # still says what is wrong


def test_001_malformed_database_url_does_not_echo_the_password(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MLCOST_DATABASE_URL", f"postgresql://u:{CANARY}@127.0.0.1:notaport/db")
    assert CANARY not in _migrate_output()


def test_001_undecodable_database_url_does_not_echo_the_password(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MLCOST_DATABASE_URL", f"postgresql://u:%CA{CANARY}@127.0.0.1:1/db")
    assert CANARY not in _migrate_output()


def test_001_invalid_config_value_does_not_echo_secrets(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MLCOST_ADMIN_TOKEN", CANARY)
    monkeypatch.setenv("MLCOST_DATABASE_URL", f"postgresql://u:{CANARY}@127.0.0.1:1/db")
    monkeypatch.setenv("MLCOST_ENGINE__LOOKBACK_DAYS", "99")
    output = _migrate_output()
    assert CANARY not in output
    assert "lookback_days" in output


def test_001_broken_yaml_does_not_echo_file_contents(isolated_env: Path) -> None:
    path = isolated_env / "mlcost.yaml"
    path.write_text(f"cluster: [unclosed {CANARY}\n")
    output = _migrate_output("--config", str(path))
    assert CANARY not in output
    assert "line" in output  # the location is still reported


# --------------------------------------------------------------------------- BR-REVIEW-002


def test_002_node_is_part_of_the_k8s_allocation_identity() -> None:
    row = make_k8s_allocation(pod="__idle__", node="mlcost-worker")
    assert row.node == "mlcost-worker"
    assert make_k8s_allocation().node == ""  # NOT NULL in SQL, part of the primary key


# --------------------------------------------------------------------------- BR-REVIEW-004


def test_004_zero_duration_billing_row_is_rejected() -> None:
    instant = datetime(2026, 12, 1, 5, tzinfo=UTC)
    with pytest.raises(ValidationError, match="charge_period_end must be after"):
        make_cost_line_item(charge_period_start=instant, charge_period_end=instant)


# --------------------------------------------------------------------------- BR-REVIEW-005


def test_005_json_number_cannot_silently_lose_money_digits() -> None:
    adapter = TypeAdapter(Money)
    with pytest.raises(ValidationError, match="float"):
        adapter.validate_json("999999999999.123456")
    assert adapter.validate_json('"999999999999.123456"') == Decimal("999999999999.123456")
    assert adapter.validate_json("12") == Decimal("12.000000")  # JSON integers are exact


def test_005_python_float_is_rejected_by_money_fields() -> None:
    with pytest.raises(ValidationError, match="float"):
        make_allocated_cost(amount_usd=1.5)


def test_005_unquoted_yaml_float_is_rejected_in_config(isolated_env: Path) -> None:
    path = isolated_env / "mlcost.yaml"
    path.write_text("engine:\n  conservation_tolerance_usd: 0.001\n")
    with pytest.raises(ValidationError, match="float"):
        load_config(path)


def test_005_to_money_remains_the_explicit_float_boundary() -> None:
    assert to_money(0.1) == Decimal("0.100000")


# --------------------------------------------------------------------------- BR-REVIEW-006


@pytest.mark.parametrize("raw", ["999999999999.9999995", "-999999999999.9999999"])
def test_006_to_money_rejects_rounding_that_carries_past_12_digits(raw: str) -> None:
    with pytest.raises(ValueError, match="exceeds 12 integer digits"):
        to_money(raw)


def test_006_to_money_keeps_the_largest_storable_value() -> None:
    assert to_money("999999999999.9999994") == Decimal("999999999999.999999")


# --------------------------------------------------------------------------- BR-REVIEW-008


def test_008_conservation_tolerance_cannot_exceed_one_cent() -> None:
    with pytest.raises(ValidationError, match="less than or equal to 0.01"):
        EngineConfig(conservation_tolerance_usd="500")
    with pytest.raises(ValidationError, match="less than or equal to 0.01"):
        EngineConfig(conservation_tolerance_usd="0.010001")
    assert EngineConfig(conservation_tolerance_usd="0.005").conservation_tolerance_usd == Decimal(
        "0.005000"
    )


# --------------------------------------------------------------------------- BR-REVIEW-009


def test_009_display_amount_is_always_two_places() -> None:
    row = CostRow(amount_usd="1", amount_display="1", source="opencost")
    assert row.model_dump(mode="json")["amount_display"] == "1.00"
    with pytest.raises(ValidationError, match="more than 2 decimal places"):
        CostRow(amount_usd="1", amount_display="1.005", source="opencost")


def test_009_cost_rows_only_carry_allocation_sources() -> None:
    with pytest.raises(ValidationError, match="cannot be an allocation source"):
        CostRow(amount_usd="1", amount_display="1.00", source="mlflow")


# --------------------------------------------------------------------------- BR-REVIEW-010


def test_010_k8s_quantities_fit_numeric_18_6() -> None:
    with pytest.raises(ValidationError, match="exceeds 12 integer digits"):
        make_k8s_allocation(cpu_core_hours="1000000000000")
    assert make_k8s_allocation(gpu_hours="999999999999.999999").gpu_hours > 0


def test_010_consumed_quantity_fits_numeric_24_6() -> None:
    big = "999999999999999999.999999"  # 18 integer digits
    assert make_cost_line_item(consumed_quantity=big).consumed_quantity == Decimal(big)
    with pytest.raises(ValidationError, match="exceeds 18 integer digits"):
        make_cost_line_item(consumed_quantity="1" + "0" * 18)


# --------------------------------------------------------------------------- BR-REVIEW-012


def test_012_allocate_returns_facts_details_and_its_conservation_input() -> None:
    from mlcost.engine.allocate import allocate
    from mlcost.models import AllocationResult

    assert get_type_hints(allocate)["return"] is AllocationResult
    fields = set(AllocationResult.model_fields)
    assert {"facts", "details", "conservation_input_usd", "warnings"} <= fields


def test_012_conservation_checker_receives_the_engine_config() -> None:
    from mlcost.engine.invariants import check_conservation, check_unallocated_details

    params = inspect.signature(check_conservation).parameters
    assert list(params)[:5] == ["day", "items", "allocs", "out", "tolerance_usd"]
    assert get_type_hints(check_conservation)["cfg"] is EngineConfig
    assert list(inspect.signature(check_unallocated_details).parameters) == ["out", "details"]


# --------------------------------------------------------------------------- BR-REVIEW-017


def test_017_example_config_contains_no_credentials() -> None:
    example = yaml.safe_load((REPO_ROOT / "mlcost.example.yaml").read_text())
    assert "database_url" not in example
    assert "admin_token" not in example


@pytest.mark.parametrize("key", ["database_url", "admin_token"])
def test_017_secrets_are_refused_in_the_yaml_file(isolated_env: Path, key: str) -> None:
    path = isolated_env / "mlcost.yaml"
    path.write_text(f"{key}: {CANARY}\n")
    with pytest.raises(ValueError, match="environment") as excinfo:
        load_config(path)
    assert CANARY not in str(excinfo.value)
