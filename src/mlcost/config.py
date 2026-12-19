"""Tracker configuration: ``mlcost.yaml`` plus ``MLCOST_*`` environment overrides.

The schema here is the typed form of ``mlcost.example.yaml`` (BUILD_PLAN section 8.5) and
``budgets.example.yaml`` (section 8.6). Precedence, highest first:

1. Environment variables: ``MLCOST_<FIELD>``; nested fields use ``__``, for example
   ``MLCOST_ENGINE__SHARED_POLICY=even`` or ``MLCOST_SOURCES__OPENCOST__URL=...``.
2. The YAML file: the path passed to :func:`load_config`, else ``$MLCOST_CONFIG``, else
   ``./mlcost.yaml`` when it exists.
3. Defaults below (they equal ``mlcost.example.yaml``).

Secrets (``database_url``, ``admin_token``) come only from the environment, populated from a
Kubernetes Secret: :func:`load_config` refuses them in the YAML file. They are
:class:`pydantic.SecretStr`, so they never appear in ``repr`` output or logs.

Money values in YAML must be quoted strings or integers (``"0.01"``, not ``0.01``): an unquoted
decimal is parsed as a binary float and is rejected rather than silently rounded.

Budget loading and syncing to the ``budgets`` table belong to task 3.4.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

import psycopg
import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from mlcost.models import Budget, DisplayCurrency, Money, Rate, SharedPolicy

CONFIG_ENV_VAR = "MLCOST_CONFIG"
DEFAULT_CONFIG_PATH = Path("mlcost.yaml")


class _Section(BaseModel):
    """Config sections reject unknown keys, so a typo in mlcost.yaml is an error."""

    model_config = ConfigDict(extra="forbid", validate_default=True)


class OpenCostSourceConfig(_Section):
    enabled: bool = True
    url: str = "http://opencost.opencost.svc:9003"


class SyntheticSourceConfig(_Section):
    enabled: bool = True
    path: str = "/data/synthetic"


class AwsFocusSourceConfig(_Section):
    enabled: bool = False
    uri: str = ""
    region: str = "ap-south-1"

    @model_validator(mode="after")
    def _uri_when_enabled(self) -> Self:
        if self.enabled and not self.uri:
            raise ValueError("sources.aws_focus.uri is required when the source is enabled")
        return self


class GcpBillingSourceConfig(_Section):
    enabled: bool = False
    project: str = ""
    dataset: str = ""
    table: str = ""

    @model_validator(mode="after")
    def _table_when_enabled(self) -> Self:
        if self.enabled and not (self.project and self.dataset and self.table):
            raise ValueError(
                "sources.gcp_billing.project, dataset and table are required when enabled"
            )
        return self


class MlflowSourceConfig(_Section):
    enabled: bool = True
    tracking_uri: str = "http://mlflow.mlflow.svc:5000"


class PromUsageSourceConfig(_Section):
    enabled: bool = True
    url: str = "http://kube-prometheus-stack-prometheus.monitoring.svc:9090"
    query: str = "sum by (model) (increase(inference_requests_total[1d]))"


class SourcesConfig(_Section):
    opencost: OpenCostSourceConfig = Field(default_factory=OpenCostSourceConfig)
    synthetic: SyntheticSourceConfig = Field(default_factory=SyntheticSourceConfig)
    aws_focus: AwsFocusSourceConfig = Field(default_factory=AwsFocusSourceConfig)
    gcp_billing: GcpBillingSourceConfig = Field(default_factory=GcpBillingSourceConfig)
    mlflow: MlflowSourceConfig = Field(default_factory=MlflowSourceConfig)
    prom_usage: PromUsageSourceConfig = Field(default_factory=PromUsageSourceConfig)


MAX_CONSERVATION_TOLERANCE_USD = Decimal("0.01")
SECRET_KEYS = ("database_url", "admin_token")


class ConfigError(ValueError):
    """A configuration problem described by mlcost itself; its message never holds a secret."""


class EngineConfig(_Section):
    """Allocation engine settings (BUILD_PLAN section 9)."""

    shared_policy: SharedPolicy = SharedPolicy.PROPORTIONAL
    shared_namespaces: list[str] = Field(
        default_factory=lambda: ["kube-system", "monitoring", "opencost", "kyverno", "mlcost"]
    )
    ml_namespaces: list[str] = Field(default_factory=lambda: ["ml-train", "ml-serve", "ml-sandbox"])
    use_effective_cost: bool = True
    reconcile_nodes: bool = True
    lookback_days: int = Field(default=3, ge=0, le=31)
    # The invariant allows at most one cent of daily drift (AGENTS.md); stricter is fine.
    conservation_tolerance_usd: Money = Field(
        default=Decimal("0.010000"), ge=0, le=MAX_CONSERVATION_TOLERANCE_USD
    )

    @model_validator(mode="after")
    def _disjoint_namespaces(self) -> Self:
        overlap = set(self.shared_namespaces) & set(self.ml_namespaces)
        if overlap:
            raise ValueError(f"namespaces cannot be both shared and ML: {sorted(overlap)}")
        return self


class ExperimentsConfig(_Section):
    """How cost per metric point is computed for the Experiments views."""

    quality_metric: str | None = "val_auc"
    higher_is_better: bool = True


class MlcostConfig(BaseSettings):
    """The whole tracker configuration."""

    model_config = SettingsConfigDict(
        env_prefix="MLCOST_",
        env_nested_delimiter="__",
        extra="forbid",
    )

    cluster: str = Field(default="kind-mlcost", min_length=1)
    display_currency: DisplayCurrency = DisplayCurrency.INR
    usd_to_inr: Rate = Decimal("84.000000")
    database_url: SecretStr
    admin_token: SecretStr | None = None
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    engine: EngineConfig = Field(default_factory=EngineConfig)
    experiments: ExperimentsConfig = Field(default_factory=ExperimentsConfig)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Environment beats the YAML file (passed as init kwargs). No .env files: secrets come
        # from the process environment only.
        return (env_settings, init_settings, file_secret_settings)

    def usd_to_display_rate(self, currency: DisplayCurrency | None = None) -> Decimal:
        """Display units per USD for ``currency`` (default: the configured display currency)."""
        chosen = currency or self.display_currency
        if chosen is DisplayCurrency.USD:
            return Decimal(1)
        return self.usd_to_inr


def load_config(path: Path | str | None = None) -> MlcostConfig:
    """Load the tracker config from YAML plus environment overrides.

    An explicit ``path`` (or ``$MLCOST_CONFIG``) must exist. Without either, ``./mlcost.yaml``
    is used when present, otherwise the config comes from the environment and defaults alone.
    """
    explicit = path if path is not None else os.environ.get(CONFIG_ENV_VAR)
    config_path = Path(explicit) if explicit else DEFAULT_CONFIG_PATH
    data: dict[str, Any] = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"{config_path} must contain a YAML mapping at the top level")
        data = loaded
        for key in SECRET_KEYS:
            if key in data:  # never echo the value
                raise ConfigError(
                    f"{config_path}: {key} must come from the environment "
                    f"(MLCOST_{key.upper()}), never from the YAML file"
                )
    elif explicit:
        raise FileNotFoundError(f"config file not found: {config_path}")
    return MlcostConfig(**data)


# ---------------------------------------------------------------------------
# budgets.yaml (BUILD_PLAN section 8.6)
# ---------------------------------------------------------------------------


class AnomalyConfig(_Section):
    spike_factor: float = Field(default=2.0, gt=1.0)  # ratio, not money
    min_daily_usd: Money = Field(default=Decimal("1.000000"), ge=0)


class BudgetsFile(_Section):
    """The typed form of ``budgets.yaml``."""

    budgets: list[Budget] = Field(default_factory=list)
    anomaly: AnomalyConfig = Field(default_factory=AnomalyConfig)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        ids = [budget.id for budget in self.budgets]
        duplicates = sorted({budget_id for budget_id in ids if ids.count(budget_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate budget ids: {duplicates}")
        return self


def load_budgets(path: Path | str) -> BudgetsFile:
    """Load and validate ``budgets.yaml``. Task 3.4 (Claude Code)."""
    raise NotImplementedError("Task 3.4: load budgets.yaml into BudgetsFile")


def sync_budgets(conn: psycopg.Connection[Any], budgets: BudgetsFile) -> None:
    """Upsert budgets into the ``budgets`` table and delete removed ones. Task 3.4."""
    raise NotImplementedError("Task 3.4: sync budgets to the budgets table")
