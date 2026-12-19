"""Regression tests for the task 0.1B re-review residuals: BR-REVIEW-001 and BR-REVIEW-009.

Synthetic credentials only. Every CLI case checks stdout and stderr separately.
"""

from __future__ import annotations

import subprocess
import sys
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from mlcost.cli import app, describe_config_error, describe_connection_error
from mlcost.models import (
    CostRow,
    ModelDetail,
    UnallocatedOffender,
    UnallocatedResponse,
    Window,
    to_display_amount,
)

runner = CliRunner()
CANARY = "SYNTH-CANARY-91c2"


# --------------------------------------------------------------------------- BR-REVIEW-001


def _migrate(*args: str) -> tuple[str, str]:
    result = runner.invoke(app, ["migrate", *args])
    assert result.exit_code == 2
    assert "Traceback" not in result.stdout + result.stderr
    return result.stdout, result.stderr


def _assert_clean(stdout: str, stderr: str) -> None:
    assert CANARY not in stdout
    assert CANARY not in stderr


@pytest.mark.parametrize(
    ("url", "category"),
    [
        # Codex 0.1B: urlsplit().password misses a query-string password.
        (f"postgresql://u@127.0.0.1:1/db?password={CANARY}%xx", "malformed"),
        (f"{CANARY}-not-a-url", "malformed"),
        (f"postgresql://u:{CANARY}@127.0.0.1:notaport/db", "malformed"),
        (f"postgresql://u:%CA{CANARY}@127.0.0.1:1/db", "malformed"),
        (f"postgresql://u@127.0.0.1:1/db?password={CANARY}", "could not connect"),
        (f"postgresql://u:{CANARY}@127.0.0.1:1/db", "could not connect"),
    ],
)
def test_001_database_url_failures_never_echo_the_url(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, url: str, category: str
) -> None:
    monkeypatch.setenv("MLCOST_DATABASE_URL", url)
    stdout, stderr = _migrate()
    _assert_clean(stdout, stderr)
    assert category in stderr  # still actionable


def test_001_lowercase_environment_names_are_protected_in_a_real_process(
    tmp_path: Path,
) -> None:
    """pydantic-settings matches env names case-insensitively; so must the protection."""
    env = {
        "PATH": "/usr/bin:/bin",
        "mlcost_database_url": f"{CANARY}-lower",
        "mlcost_admin_token": CANARY,
    }
    proc = subprocess.run(
        [sys.executable, "-m", "mlcost.cli", "migrate"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 2
    _assert_clean(proc.stdout, proc.stderr)
    assert "database URL is malformed" in proc.stderr


def test_001_lowercase_admin_token_with_missing_url(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("mlcost_admin_token", CANARY)
    stdout, stderr = _migrate()
    _assert_clean(stdout, stderr)
    assert "database_url" in stderr


@pytest.mark.parametrize(
    "text",
    [
        f"admin_token: *{CANARY}\n",  # undefined alias: PyYAML quotes the alias name
        f"cluster: [unclosed {CANARY}\n",
        f"cluster: '{CANARY}\n",
        f"\tcluster: {CANARY}\n",
    ],
)
def test_001_yaml_errors_report_position_only(isolated_env: Path, text: str) -> None:
    path = isolated_env / "mlcost.yaml"
    path.write_text(text)
    stdout, stderr = _migrate("--config", str(path))
    _assert_clean(stdout, stderr)
    assert "invalid YAML at line" in stderr


def test_001_validation_errors_never_carry_input(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MLCOST_DATABASE_URL", f"postgresql://u:{CANARY}@127.0.0.1:1/db")
    monkeypatch.setenv("MLCOST_ADMIN_TOKEN", CANARY)
    monkeypatch.setenv("MLCOST_CLUSTER", "")  # min_length=1
    monkeypatch.setenv("MLCOST_ENGINE__SHARED_POLICY", CANARY)  # enum: input not echoed
    stdout, stderr = _migrate()
    _assert_clean(stdout, stderr)
    assert "invalid configuration" in stderr
    assert "engine.shared_policy" in stderr and "cluster" in stderr


def test_001_secret_in_yaml_is_refused_without_echo(isolated_env: Path) -> None:
    path = isolated_env / "mlcost.yaml"
    path.write_text(f"database_url: postgresql://u:{CANARY}@h/db\n")
    stdout, stderr = _migrate("--config", str(path))
    _assert_clean(stdout, stderr)
    assert "must come from the environment" in stderr


def test_001_custom_validator_messages_are_reported_by_type_only(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A custom validator may quote its input (here a namespace), so only its type is shown."""
    monkeypatch.setenv("MLCOST_DATABASE_URL", "postgresql://u@127.0.0.1:1/db")
    monkeypatch.setenv("MLCOST_ENGINE__SHARED_NAMESPACES", f'["{CANARY.lower()}"]')
    monkeypatch.setenv("MLCOST_ENGINE__ML_NAMESPACES", f'["{CANARY.lower()}"]')
    stdout, stderr = _migrate()
    assert CANARY.lower() not in stdout + stderr
    assert "invalid configuration: engine: value_error" in stderr


def test_001_unreadable_config_file_names_the_path_and_reason() -> None:
    message = describe_config_error(PermissionError(13, "Permission denied", "/etc/mlcost.yaml"))
    assert message == "cannot read the config file /etc/mlcost.yaml: Permission denied"


@pytest.mark.parametrize("describe", [describe_config_error, describe_connection_error])
def test_001_unexpected_errors_are_withheld(describe: object) -> None:
    message = describe(RuntimeError(f"boom {CANARY}"))  # type: ignore[operator]
    assert CANARY not in message
    assert "RuntimeError" in message


# --------------------------------------------------------------------------- BR-REVIEW-009

WINDOW = Window(start="2026-12-01", end="2026-12-02")
DISPLAY = {"currency": "INR", "usd_to_display_rate": "84"}


def test_009_unallocated_offender_only_carries_allocation_sources() -> None:
    with pytest.raises(ValidationError, match="cannot be an allocation source"):
        UnallocatedOffender(
            reason="missing_label",
            source="mlflow",
            namespace="",
            resource="",
            amount_usd="1",
            amount_display="1",
        )


def test_009_nested_offender_source_is_validated() -> None:
    bad = {
        "reason": "missing_label",
        "source": "prom_usage",
        "namespace": "ml-sandbox",
        "resource": "job",
        "amount_usd": "1",
        "amount_display": "84",
    }
    with pytest.raises(ValidationError, match="top_offenders"):
        UnallocatedResponse(
            window=WINDOW,
            display=DISPLAY,
            total_usd="1",
            unallocated_usd="1",
            by_reason=[],
            top_offenders=[bad],
        )


def _model_detail(requests: object) -> ModelDetail:
    return ModelDetail(
        model="m",
        window=WINDOW,
        display=DISPLAY,
        total_usd="1",
        total_display="84",
        by_stage=[],
        by_cost_type=[],
        by_experiment=[],
        requests=requests,
    )


def test_009_model_detail_rejects_negative_requests() -> None:
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        _model_detail(-1)


@pytest.mark.parametrize("requests", [0, None, 1, 9223372036854775807])
def test_009_model_detail_keeps_zero_null_and_large_requests(requests: int | None) -> None:
    assert _model_detail(requests).requests == requests


def test_009_display_accepts_the_codex_boundary_product() -> None:
    amount = to_display_amount(Decimal("999999999999.999999"), Decimal("1000001"))
    assert str(amount) == "1000000999999999999.00"
    row = CostRow(amount_usd="999999999999.999999", amount_display=amount, source="opencost")
    assert row.model_dump(mode="json")["amount_display"] == "1000000999999999999.00"


@pytest.mark.parametrize("sign", [1, -1])
def test_009_display_accepts_the_largest_money_times_rate_product(sign: int) -> None:
    largest = Decimal("999999999999.999999")
    amount = to_display_amount(sign * largest, largest)
    with localcontext() as ctx:
        ctx.prec = 90
        exact = (sign * largest * largest).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    assert amount == exact
    assert str(abs(amount)) == "999999999999999998000000.00"
    row = CostRow(amount_usd=sign * largest, amount_display=amount, source="opencost")
    assert row.amount_display == exact


def test_009_display_product_is_exact_beyond_28_digits() -> None:
    """The default 28-digit context would round the product before quantizing it."""
    amount_usd = Decimal("641965324007.936380")
    rate = Decimal("489384802506.855901")
    with localcontext() as ctx:
        ctx.prec = 90
        exact = (amount_usd * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    assert str(exact) == "314168073305873704465696.29"  # 28 digits would give ...696.28
    assert to_display_amount(amount_usd, rate) == exact


def test_009_display_still_rejects_more_than_two_places_and_beyond_24_digits() -> None:
    with pytest.raises(ValidationError, match="more than 2 decimal places"):
        CostRow(amount_usd="1", amount_display="1.001", source="opencost")
    with pytest.raises(ValidationError, match="exceeds 24 integer digits"):
        CostRow(amount_usd="1", amount_display="1" + "0" * 24, source="opencost")
