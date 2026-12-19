"""Tracker configuration: the committed examples load, env overrides YAML, secrets stay secret."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from factories import REPO_ROOT
from mlcost.config import BudgetsFile, MlcostConfig, load_config
from mlcost.models import DisplayCurrency, ScopeType, SharedPolicy

EXAMPLE = REPO_ROOT / "mlcost.example.yaml"
BUDGETS_EXAMPLE = REPO_ROOT / "budgets.example.yaml"


@pytest.fixture
def db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The database URL, which only the environment may supply."""
    monkeypatch.setenv("MLCOST_DATABASE_URL", "postgresql://mlcost@postgres:5432/mlcost")


def test_example_config_loads_with_the_documented_values(isolated_env: Path, db_env: None) -> None:
    cfg = load_config(EXAMPLE)
    assert cfg.cluster == "kind-mlcost"
    assert cfg.display_currency is DisplayCurrency.INR
    assert cfg.usd_to_inr == Decimal("84.000000")
    assert cfg.engine.shared_policy is SharedPolicy.PROPORTIONAL
    assert cfg.engine.conservation_tolerance_usd == Decimal("0.010000")
    assert cfg.engine.lookback_days == 3
    assert cfg.sources.opencost.url == "http://opencost.opencost.svc:9003"
    assert cfg.sources.aws_focus.enabled is False
    assert cfg.experiments.quality_metric == "val_auc"


def test_defaults_match_the_example_file(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code defaults and mlcost.example.yaml must not drift apart."""
    monkeypatch.setenv("MLCOST_DATABASE_URL", "postgresql://mlcost@postgres:5432/mlcost")
    from_defaults = load_config().model_dump(mode="json", exclude={"database_url"})
    from_example = load_config(EXAMPLE).model_dump(mode="json", exclude={"database_url"})
    from_defaults["sources"]["aws_focus"]["uri"] = from_example["sources"]["aws_focus"]["uri"]
    for key in ("project", "dataset", "table"):
        from_defaults["sources"]["gcp_billing"][key] = from_example["sources"]["gcp_billing"][key]
    assert from_defaults == from_example


def test_environment_overrides_yaml(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MLCOST_ENGINE__SHARED_POLICY", "even")
    monkeypatch.setenv("MLCOST_DISPLAY_CURRENCY", "USD")
    monkeypatch.setenv("MLCOST_DATABASE_URL", "postgresql://u:from-env@db:5432/x")
    cfg = load_config(EXAMPLE)
    assert cfg.engine.shared_policy is SharedPolicy.EVEN
    assert cfg.display_currency is DisplayCurrency.USD
    assert cfg.database_url.get_secret_value().endswith("from-env@db:5432/x")
    assert cfg.engine.lookback_days == 3  # untouched keys still come from the file


def test_secrets_never_appear_in_repr(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MLCOST_ADMIN_TOKEN", "super-secret-token")
    monkeypatch.setenv("MLCOST_DATABASE_URL", "postgresql://mlcost:db-secret@postgres/mlcost")
    cfg = load_config(EXAMPLE)
    rendered = repr(cfg) + str(cfg) + cfg.model_dump_json()
    assert "super-secret-token" not in rendered
    assert "db-secret" not in rendered


def test_config_path_from_environment(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, db_env: None
) -> None:
    monkeypatch.setenv("MLCOST_CONFIG", str(EXAMPLE))
    assert load_config().cluster == "kind-mlcost"


def test_explicit_missing_file_is_an_error(isolated_env: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(isolated_env / "nope.yaml")


def test_database_url_is_required(isolated_env: Path) -> None:
    with pytest.raises(ValidationError, match="database_url"):
        load_config()


def _write(tmp: Path, data: object) -> Path:
    path = tmp / "mlcost.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"databse_url": "typo"}, "Extra inputs are not permitted"),
        ({"engine": {"shared_polcy": "even"}}, "Extra inputs are not permitted"),
        ({"engine": {"shared_policy": "sometimes"}}, "Input should be"),
        ({"engine": {"lookback_days": 40}}, "less than or equal to 31"),
        ({"engine": {"shared_namespaces": ["ml-train"]}}, "both shared and ML"),
        ({"engine": {"conservation_tolerance_usd": -1}}, "greater than or equal to 0"),
        ({"sources": {"aws_focus": {"enabled": True}}}, "uri is required"),
        ({"sources": {"gcp_billing": {"enabled": True}}}, "required when enabled"),
        ({"usd_to_inr": 0}, "greater than 0"),
        ({"display_currency": "EUR"}, "Input should be"),
    ],
)
def test_invalid_config_is_rejected(
    isolated_env: Path, db_env: None, patch: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        load_config(_write(isolated_env, patch))


def test_top_level_must_be_a_mapping(isolated_env: Path) -> None:
    with pytest.raises(ValueError, match="YAML mapping"):
        load_config(_write(isolated_env, ["not", "a", "mapping"]))


def test_display_rate(isolated_env: Path, db_env: None) -> None:
    cfg = load_config(EXAMPLE)
    assert cfg.usd_to_display_rate() == Decimal("84.000000")
    assert cfg.usd_to_display_rate(DisplayCurrency.USD) == Decimal(1)


def test_budgets_example_validates() -> None:
    budgets = BudgetsFile.model_validate(yaml.safe_load(BUDGETS_EXAMPLE.read_text()))
    assert [b.id for b in budgets.budgets] == ["growth-team", "churn-predictor", "total"]
    assert budgets.budgets[2].scope_type is ScopeType.TOTAL
    assert budgets.budgets[1].thresholds == [50, 80, 100]
    assert budgets.anomaly.min_daily_usd == Decimal("1.000000")


def test_duplicate_budget_ids_are_rejected() -> None:
    entry = {"id": "x", "scope_type": "team", "scope_value": "growth", "amount_usd": 1}
    with pytest.raises(ValidationError, match="duplicate budget ids"):
        BudgetsFile.model_validate({"budgets": [entry, entry]})


def test_config_class_is_a_settings_model() -> None:
    assert MlcostConfig.model_config.get("env_prefix") == "MLCOST_"
