"""BurnRate shared data contract.

This module mirrors ``contracts/schema.sql`` (database rows) and ``contracts/openapi.yaml``
(API responses), and encodes ``contracts/labels.md`` and ``contracts/focus_columns.md`` as
constants. It is part of **the contract**: change it only in a PR titled ``contract: ...``,
authored through Claude Code, with a ``CHANGELOG.md`` entry. ``tests/contract/`` fails if this
module drifts from the files in ``contracts/``.

Money rules
-----------
* Money is :class:`decimal.Decimal`, never ``float``. Database columns are ``NUMERIC(18,6)``
  (USD) and ``NUMERIC(18,2)`` for budgets.
* :data:`Money` fields reject any value that does not fit 6 decimal places **exactly**; they
  never round silently. Round explicitly with :func:`to_money` (banker's rounding,
  ``ROUND_HALF_EVEN``) at the boundary where precision is lost.
* No contract decimal type accepts a ``float``: a Python float, a JSON number with a fraction
  or an unquoted YAML decimal may already have lost digits, and no conversion recovers them.
  Pass strings, integers or ``Decimal``. The one deliberate float boundary is
  :func:`to_money` (for unavoidable external floats such as OpenCost's), which converts
  through ``repr``.
* In JSON, money is a fixed-point decimal **string** (``"12.500000"``), so no client parses it
  into a binary float by accident.

Time rules
----------
* Every ``datetime`` is timezone-aware and normalised to UTC. Every ``date`` is a UTC day.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, date
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from enum import StrEnum
from typing import Annotated, Final, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    PlainSerializer,
    StringConstraints,
    WithJsonSchema,
    field_validator,
    model_validator,
)

# =============================================================================
# Label taxonomy (contracts/labels.md)
# =============================================================================

SHARED_MODEL: Final = "__shared__"
"""Model name for shared cost that was kept rather than spread (policy ``none``, tax, ...)."""

UNALLOCATED_MODEL: Final = "__unallocated__"
"""Model name for cost that could not be attributed; always carries a ``reason``."""

RESERVED_MODELS: Final = frozenset({SHARED_MODEL, UNALLOCATED_MODEL})

IDLE_POD: Final = "__idle__"
"""``k8s_allocations.pod`` value for OpenCost idle rows."""

LABEL_KEYS: Final = ("ml-model", "ml-experiment", "ml-team", "ml-stage", "ml-run-id", "ml-env")
REQUIRED_LABEL_KEYS: Final = ("ml-model", "ml-team", "ml-stage")
"""Always required on ML workloads. ``ml-experiment`` is required for train/eval stages."""

EXPERIMENT_REQUIRED_STAGES: Final = ("train", "eval")
STAGES: Final = ("train", "serve", "eval", "data-prep", "notebook")
ENVS: Final = ("dev", "staging", "prod")

LABEL_VALUE_PATTERN: Final = r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$"
"""Pattern for ``ml-model``, ``ml-experiment`` and ``ml-team`` values (1-63 chars)."""

AWS_USER_TAG_PREFIX: Final = "user:"
"""Prefix AWS FOCUS exports put on user-defined tags; stripped by the normaliser."""

_LABEL_VALUE_RE: Final = re.compile(LABEL_VALUE_PATTERN)


def is_valid_label_value(value: str) -> bool:
    """Return True if ``value`` is a valid ``ml-model`` / ``ml-experiment`` / ``ml-team``."""
    return _LABEL_VALUE_RE.fullmatch(value) is not None


# =============================================================================
# Enumerations (values must equal the CHECK constraints in contracts/schema.sql)
# =============================================================================


class CostType(StrEnum):
    """What an allocated amount paid for (``allocated_costs.cost_type``)."""

    COMPUTE_CPU = "compute_cpu"
    COMPUTE_GPU = "compute_gpu"
    MEMORY = "memory"
    STORAGE = "storage"  # PVs and object storage
    NETWORK = "network"  # egress, load balancers
    MANAGED_SERVICE = "managed_service"  # BigQuery, SageMaker, Vertex AI, ...
    SHARED = "shared"  # spread system / idle cost
    OTHER = "other"  # tax, unmatched credits, anything else


class Method(StrEnum):
    """How an amount was attributed (``allocated_costs.method``)."""

    DIRECT = "direct"
    PROPORTIONAL = "proportional"
    EVEN = "even"
    NONE = "none"


class SharedPolicy(StrEnum):
    """How the shared pool (idle + system namespaces + cluster fees) is spread."""

    PROPORTIONAL = "proportional"
    EVEN = "even"
    NONE = "none"


class Source(StrEnum):
    """Every data source. Subsets apply per table, see the frozensets below."""

    OPENCOST = "opencost"
    AWS_FOCUS = "aws_focus"
    GCP_BILLING = "gcp_billing"
    SYNTHETIC = "synthetic"
    MLFLOW = "mlflow"
    PROM_USAGE = "prom_usage"


BILLING_SOURCES: Final = frozenset({Source.AWS_FOCUS, Source.GCP_BILLING, Source.SYNTHETIC})
"""Allowed in ``cost_line_items.source``."""

ALLOCATION_SOURCES: Final = frozenset({Source.OPENCOST} | BILLING_SOURCES)
"""Allowed in ``allocated_costs.source`` and ``unallocated_details.source``. Kubernetes-derived
rows use ``opencost`` (even after reconciliation scaled them to billed cost); rows derived from
a billing line use that line's source."""


class ChargeCategory(StrEnum):
    """FOCUS ``ChargeCategory`` values (``cost_line_items.charge_category``)."""

    USAGE = "Usage"
    PURCHASE = "Purchase"
    TAX = "Tax"
    CREDIT = "Credit"
    ADJUSTMENT = "Adjustment"


class UnallocatedReason(StrEnum):
    """Known ``reason`` values for ``__unallocated__`` rows."""

    MISSING_LABEL = "missing_label"  # user pod without ml-model
    INVALID_LABEL = "invalid_label"  # ml-model present but breaks the value pattern
    UNTAGGED_CLOUD_RESOURCE = "untagged_cloud_resource"  # billing row without ml-model tag
    RECONCILIATION_RESIDUAL = (
        "reconciliation_residual"  # billed node cost left over after a clamped factor
    )


class ScopeType(StrEnum):
    """What a budget covers (``budgets.scope_type``)."""

    MODEL = "model"
    TEAM = "team"
    EXPERIMENT = "experiment"
    TOTAL = "total"


TOTAL_SCOPE_VALUE: Final = "all"
"""The only valid ``scope_value`` for a ``total`` budget."""


class Channel(StrEnum):
    """Alert notification channels (``budgets.channels``)."""

    DISCORD = "discord"
    SLACK = "slack"
    EMAIL = "email"


class EngineRunStatus(StrEnum):
    """``engine_runs.status``. A row is inserted as ``running`` and finished as ok/failed."""

    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"


class DisplayCurrency(StrEnum):
    """Currencies the API, CLI and dashboards can display. Storage is always USD."""

    USD = "USD"
    INR = "INR"


class GroupByKey(StrEnum):
    """Dimensions accepted by ``group_by`` on the costs endpoints (allow-list)."""

    MODEL = "model"
    EXPERIMENT = "experiment"
    TEAM = "team"
    STAGE = "stage"
    ENV = "env"
    COST_TYPE = "cost_type"
    SOURCE = "source"


# =============================================================================
# Decimal types
# =============================================================================

MONEY_PLACES: Final = 6
MONEY_QUANTUM: Final = Decimal("0.000001")
MONEY_MAX_INTEGER_DIGITS: Final = 12  # NUMERIC(18,6)
BUDGET_PLACES: Final = 2
BUDGET_QUANTUM: Final = Decimal("0.01")
DISPLAY_PLACES: Final = 2
DISPLAY_QUANTUM: Final = Decimal("0.01")
# A display amount is Money (12 integer digits) times a Rate (12 integer digits).
DISPLAY_MAX_INTEGER_DIGITS: Final = 2 * MONEY_MAX_INTEGER_DIGITS
# Enough significant digits for that product exactly (24 + 12 decimals) before quantizing.
DISPLAY_CONTEXT_PRECISION: Final = 2 * (MONEY_MAX_INTEGER_DIGITS + MONEY_PLACES) + 4

MONEY_JSON_PATTERN: Final = r"^-?\d{1,12}\.\d{6}$"
BUDGET_JSON_PATTERN: Final = r"^\d{1,16}\.\d{2}$"
DISPLAY_JSON_PATTERN: Final = r"^-?\d+\.\d{2}$"


def _coerce_decimal(value: object, *, allow_float: bool = False) -> Decimal:
    """Convert an input to Decimal without ever doing float arithmetic.

    ``bool`` is rejected (it is an ``int`` subclass and never a meaningful amount). ``float`` is
    rejected unless ``allow_float``: a binary float (a Python float, a JSON number with a
    fraction, an unquoted YAML decimal) may already have lost digits, and no conversion can
    recover them. Only :func:`to_money` accepts floats, as the explicit collector boundary; it
    converts through ``repr``. Every rejection is a ``ValueError`` so pydantic reports it as a
    ``ValidationError``.
    """
    if isinstance(value, bool):
        raise ValueError("a boolean is not a decimal amount")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not allow_float:
            raise ValueError(
                "a float is not accepted as an exact decimal (binary floats lose digits); "
                "pass a string or Decimal, or convert explicitly with mlcost.models.to_money"
            )
        result = Decimal(repr(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a decimal number: {value!r}") from exc
    else:
        raise ValueError(f"cannot interpret {type(value).__name__} as a decimal amount")
    if not result.is_finite():
        raise ValueError("amount must be finite (no NaN or Infinity)")
    return result


def to_money(value: Decimal | int | str | float) -> Decimal:
    """Round any numeric input to 6 decimal places with banker's rounding.

    This is the **only** sanctioned way to lose precision on a money value. Use it at
    boundaries (parsing OpenCost floats, dividing a shared pool) and nowhere implicitly.
    """
    amount = _coerce_decimal(value, allow_float=True)
    too_big = ValueError(f"{amount} exceeds {MONEY_MAX_INTEGER_DIGITS} integer digits")
    if amount and amount.adjusted() >= MONEY_MAX_INTEGER_DIGITS:
        raise too_big  # checked first: quantize() raises InvalidOperation on huge values
    rounded = amount.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_EVEN)
    if rounded and rounded.adjusted() >= MONEY_MAX_INTEGER_DIGITS:
        raise too_big  # rounding carried into a 13th integer digit
    return rounded


def to_display_amount(amount_usd: Decimal, usd_to_display_rate: Decimal) -> Decimal:
    """Convert a USD amount for display: ``round_half_even(amount_usd * rate, 2)``.

    Display amounts are for humans only. Never store them or feed them back into sums.
    """
    # The default 28-digit context would round the product before quantizing (double rounding).
    with localcontext() as ctx:
        ctx.prec = DISPLAY_CONTEXT_PRECISION
        return (amount_usd * usd_to_display_rate).quantize(
            DISPLAY_QUANTUM, rounding=ROUND_HALF_EVEN
        )


def _exact_places(
    places: int, quantum: Decimal, max_integer_digits: int
) -> Callable[[object], Decimal]:
    """Build a validator that accepts a value only if it fits ``places`` decimals exactly.

    The returned value is re-quantized to exactly ``places`` (``Decimal("1.5")`` becomes
    ``Decimal("1.500000")`` for money); that changes the representation, never the value.
    """

    def validate(value: object) -> Decimal:
        amount = _coerce_decimal(value)
        # Check the magnitude first: quantize() raises InvalidOperation (not ValueError) when
        # the result would exceed the decimal context precision.
        if amount and amount.adjusted() >= max_integer_digits:
            raise ValueError(f"{amount} exceeds {max_integer_digits} integer digits")
        quantized = amount.quantize(quantum)
        if quantized != amount:
            raise ValueError(
                f"{amount} has more than {places} decimal places; round it explicitly "
                f"(mlcost.models.to_money) before building the model"
            )
        return quantized

    return validate


_money = _exact_places(MONEY_PLACES, MONEY_QUANTUM, MONEY_MAX_INTEGER_DIGITS)
_budget = _exact_places(BUDGET_PLACES, BUDGET_QUANTUM, 16)
_display = _exact_places(DISPLAY_PLACES, DISPLAY_QUANTUM, DISPLAY_MAX_INTEGER_DIGITS)
_quantity_18_6 = _exact_places(6, Decimal("0.000001"), 12)
_quantity_24_6 = _exact_places(6, Decimal("0.000001"), 18)
_quantity_24_2 = _exact_places(2, Decimal("0.01"), 22)


def _fixed_point(value: Decimal) -> str:
    """Serialise a Decimal as fixed-point text (never scientific notation)."""
    return format(value, "f")


Money = Annotated[
    Decimal,
    BeforeValidator(_money),
    PlainSerializer(_fixed_point, return_type=str, when_used="json"),
    WithJsonSchema(
        {"type": "string", "format": "decimal", "pattern": MONEY_JSON_PATTERN},
        mode="serialization",
    ),
]
"""USD amount, ``NUMERIC(18,6)``. Exactly 6 places; may be negative (credits)."""

BudgetAmount = Annotated[
    Decimal,
    BeforeValidator(_budget),
    Field(gt=0),
    PlainSerializer(_fixed_point, return_type=str, when_used="json"),
    WithJsonSchema(
        {"type": "string", "format": "decimal", "pattern": BUDGET_JSON_PATTERN},
        mode="serialization",
    ),
]
"""Budget size in USD, ``NUMERIC(18,2)``, strictly positive."""

DisplayAmount = Annotated[
    Decimal,
    BeforeValidator(_display),
    PlainSerializer(_fixed_point, return_type=str, when_used="json"),
    WithJsonSchema(
        {"type": "string", "format": "decimal", "pattern": DISPLAY_JSON_PATTERN},
        mode="serialization",
    ),
]
"""Amount in the display currency: exactly 2 places, up to 24 integer digits (any Money times
any Rate). Output only (see :func:`to_display_amount`)."""

Rate = Annotated[
    Decimal,
    BeforeValidator(_money),
    Field(gt=0),
    PlainSerializer(_fixed_point, return_type=str, when_used="json"),
    WithJsonSchema(
        {"type": "string", "format": "decimal", "pattern": MONEY_JSON_PATTERN},
        mode="serialization",
    ),
]
"""An exchange rate (display units per USD), up to 6 places, strictly positive."""

Quantity = Annotated[Decimal, BeforeValidator(_quantity_18_6)]
"""Kubernetes usage quantity (core-hours, GPU-hours), ``NUMERIC(18,6)``."""

LargeQuantity = Annotated[Decimal, BeforeValidator(_quantity_24_6)]
"""Billing usage quantity (``consumed_quantity``), ``NUMERIC(24,6)``."""

ByteHours = Annotated[Decimal, BeforeValidator(_quantity_24_2)]
"""RAM byte-hours, ``NUMERIC(24,2)``."""

UtcDatetime = Annotated[AwareDatetime, AfterValidator(lambda dt: dt.astimezone(UTC))]
"""Timezone-aware datetime, normalised to UTC. Naive datetimes are rejected."""

LabelValue = Annotated[str, StringConstraints(pattern=LABEL_VALUE_PATTERN)]
"""A valid ``ml-model`` / ``ml-experiment`` / ``ml-team`` value."""


def _allocation_source(value: Source) -> Source:
    if value not in ALLOCATION_SOURCES:
        raise ValueError(f"{value!r} cannot be an allocation source")
    return value


AllocationSource = Annotated[Source, AfterValidator(_allocation_source)]
"""A :class:`Source` that can appear on an allocation (OpenAPI ``AllocationSource``)."""

Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


class ContractModel(BaseModel):
    """Base for every contract model.

    Unknown fields are an error, not silently dropped. Defaults are validated too, so a default
    such as ``Decimal(0)`` is canonicalised to ``0.000000`` exactly like an input value.
    """

    model_config = ConfigDict(extra="forbid", validate_default=True)


# =============================================================================
# Table mirrors (contracts/schema.sql)
# =============================================================================


class IngestWatermark(ContractModel):
    """``ingest_watermarks``: where each source's last successful ingest stopped."""

    source: Source
    last_success_at: UtcDatetime
    cursor: dict[str, JsonValue] = Field(default_factory=dict)


class K8sAllocation(ContractModel):
    """``k8s_allocations``: one pod's OpenCost cost for one UTC day.

    The engine uses the sum of the six component costs (cpu, gpu, ram, pv, network, lb) as the
    pod's cost. ``total_cost`` is OpenCost's own total, stored for audit only.
    """

    day: date
    cluster: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    pod: str = Field(min_length=1)  # IDLE_POD for idle rows
    node: str = ""  # part of the identity: one idle row per node; "" when OpenCost gives none
    provider_id: str | None = None
    controller_kind: str | None = None
    controller: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    cpu_core_hours: Quantity = Decimal(0)
    gpu_hours: Quantity = Decimal(0)
    ram_byte_hours: ByteHours = Decimal(0)
    cpu_cost: Money = Decimal(0)
    gpu_cost: Money = Decimal(0)
    ram_cost: Money = Decimal(0)
    pv_cost: Money = Decimal(0)
    network_cost: Money = Decimal(0)
    lb_cost: Money = Decimal(0)
    total_cost: Money = Decimal(0)
    provisional: bool = False

    @property
    def component_cost(self) -> Decimal:
        """Sum of the six component costs: the amount the engine allocates for this pod."""
        return (
            self.cpu_cost
            + self.gpu_cost
            + self.ram_cost
            + self.pv_cost
            + self.network_cost
            + self.lb_cost
        )


class CostLineItem(ContractModel):
    """``cost_line_items``: one cloud billing row normalised to the FOCUS subset."""

    source: Source
    charge_period_start: UtcDatetime
    charge_period_end: UtcDatetime
    charge_category: ChargeCategory
    billed_cost: Money
    effective_cost: Money
    list_cost: Money | None = None
    billing_currency: CurrencyCode = "USD"
    provider: str = Field(min_length=1)
    billing_account_id: str | None = None
    sub_account_id: str | None = None
    service_name: str = Field(min_length=1)
    service_category: str | None = None
    resource_id: str | None = None
    resource_name: str | None = None
    region_id: str | None = None
    sku_id: str | None = None
    consumed_quantity: LargeQuantity | None = None
    consumed_unit: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    row_hash: Sha256Hex

    @field_validator("source")
    @classmethod
    def _billing_source(cls, value: Source) -> Source:
        if value not in BILLING_SOURCES:
            raise ValueError(f"{value!r} is not a billing source")
        return value

    @field_validator("tags")
    @classmethod
    def _normalised_tags(cls, value: dict[str, str]) -> dict[str, str]:
        for key in value:
            if key != key.lower() or key.startswith(AWS_USER_TAG_PREFIX):
                raise ValueError(
                    f"tag key {key!r} is not normalised: keys must be lowercase with the "
                    f"{AWS_USER_TAG_PREFIX!r} prefix stripped"
                )
        return value

    @model_validator(mode="after")
    def _period_order(self) -> Self:
        if self.charge_period_end <= self.charge_period_start:
            raise ValueError(
                "charge_period_end must be after charge_period_start (the end is exclusive; "
                "a zero-length period has no day to book its cost on)"
            )
        return self


class MLRun(ContractModel):
    """``ml_runs``: MLflow run metadata. Metrics are model-quality numbers, not money."""

    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    experiment_name: str = Field(min_length=1)
    model: str | None = None
    team: str | None = None
    status: str | None = None
    start_time: UtcDatetime | None = None
    end_time: UtcDatetime | None = None
    metrics: dict[str, float] = Field(default_factory=dict)
    params: dict[str, str] = Field(default_factory=dict)


class ModelUsage(ContractModel):
    """``model_usage``: inference requests per model per UTC day."""

    day: date
    model: str = Field(min_length=1)
    requests: int = Field(default=0, ge=0)


class EngineRun(ContractModel):
    """``engine_runs``: one allocation pass and its conservation result."""

    engine_run_id: int | None = None  # BIGSERIAL; None until inserted
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None
    days: list[date]
    status: EngineRunStatus
    total_billed_usd: Money | None = None
    total_allocated_usd: Money | None = None
    max_day_drift_usd: Money | None = None
    message: str | None = None


def _optional_label(value: str) -> str:
    if value and not is_valid_label_value(value):
        raise ValueError(f"{value!r} does not match the label value pattern")
    return value


OptionalLabel = Annotated[str, AfterValidator(_optional_label)]
"""A label value or the empty string."""


class AllocatedCost(ContractModel):
    """``allocated_costs``: the one output fact table.

    Every row is one of four kinds, enforced here and by ``allocated_costs_row_kind_chk``:

    * **direct**: a real model, ``method=direct``, empty ``reason``.
    * **spread**: a real model, ``method`` proportional or even, ``cost_type=shared``,
      empty ``experiment`` and ``reason``.
    * **shared kept**: ``model=__shared__``, ``method=none``.
    * **unallocated**: ``model=__unallocated__``, ``method=none``, a non-empty ``reason``
      (normally a :class:`UnallocatedReason` value).
    """

    day: date
    model: str
    experiment: OptionalLabel = ""
    team: OptionalLabel = ""
    stage: str = ""
    env: str = ""
    cost_type: CostType
    source: Source
    method: Method
    reason: str = ""
    amount_usd: Money
    engine_run_id: int | None = None  # set by the engine when it writes the row

    @field_validator("model")
    @classmethod
    def _model_name(cls, value: str) -> str:
        if value not in RESERVED_MODELS and not is_valid_label_value(value):
            raise ValueError(f"{value!r} is neither a valid label value nor a reserved model")
        return value

    @field_validator("stage")
    @classmethod
    def _stage(cls, value: str) -> str:
        if value and value not in STAGES:
            raise ValueError(f"stage {value!r} is not one of {STAGES}")
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: str) -> str:
        if value and value not in ENVS:
            raise ValueError(f"env {value!r} is not one of {ENVS}")
        return value

    @field_validator("source")
    @classmethod
    def _allocation_source(cls, value: Source) -> Source:
        if value not in ALLOCATION_SOURCES:
            raise ValueError(f"{value!r} cannot be an allocation source")
        return value

    @model_validator(mode="after")
    def _row_kind(self) -> Self:
        if self.model == UNALLOCATED_MODEL:
            if self.method is not Method.NONE or not self.reason:
                raise ValueError("__unallocated__ rows need method 'none' and a reason")
        elif self.model == SHARED_MODEL:
            if self.method is not Method.NONE:
                raise ValueError("__shared__ rows need method 'none'")
        elif self.method is Method.DIRECT:
            if self.reason:
                raise ValueError("direct rows must not carry a reason")
        elif self.method in (Method.PROPORTIONAL, Method.EVEN):
            if self.cost_type is not CostType.SHARED or self.experiment or self.reason:
                raise ValueError(
                    "spread rows need cost_type 'shared', an empty experiment and no reason"
                )
        else:
            raise ValueError("a real model can never have method 'none'")
        return self


class UnallocatedDetail(ContractModel):
    """``unallocated_details``: itemises the ``__unallocated__`` money by offender.

    Same money as the ``__unallocated__`` rows of ``allocated_costs``; never add the two.
    """

    day: date
    reason: str = Field(min_length=1)
    source: Source
    namespace: str = ""
    resource: str = ""
    amount_usd: Money
    engine_run_id: int | None = None

    @field_validator("source")
    @classmethod
    def _allocation_source(cls, value: Source) -> Source:
        if value not in ALLOCATION_SOURCES:
            raise ValueError(f"{value!r} cannot be an allocation source")
        return value


class Budget(ContractModel):
    """``budgets``: one budget from ``budgets.yaml``."""

    id: LabelValue
    scope_type: ScopeType
    scope_value: str = Field(min_length=1)
    period: Literal["monthly"] = "monthly"
    amount_usd: BudgetAmount
    thresholds: list[Annotated[int, Field(ge=1, le=1000)]] = Field(
        default_factory=lambda: [50, 80, 100], min_length=1
    )
    channels: list[Channel] = Field(default_factory=list)

    @field_validator("thresholds")
    @classmethod
    def _sorted_unique(cls, value: list[int]) -> list[int]:
        return sorted(set(value))

    @model_validator(mode="after")
    def _scope(self) -> Self:
        if self.scope_type is ScopeType.TOTAL:
            if self.scope_value != TOTAL_SCOPE_VALUE:
                raise ValueError(f"a total budget needs scope_value {TOTAL_SCOPE_VALUE!r}")
        elif not is_valid_label_value(self.scope_value):
            raise ValueError(f"scope_value {self.scope_value!r} is not a valid label value")
        return self


class BudgetStatus(ContractModel):
    """A budget's state for the current period (``v_budget_status`` + Python forecast).

    ``pct_spent`` and ``pct_forecast`` are percentages (ratios, not money), computed from
    Decimal and rounded to 2 places.
    """

    budget: Budget
    period_start: date
    period_end: date
    spent_usd: Money
    forecast_usd: Money
    pct_spent: float
    pct_forecast: float
    breached_thresholds: list[int]


# =============================================================================
# Engine and collector value objects
# =============================================================================


class AllocationResult(ContractModel):
    """What ``engine.allocate.allocate`` returns for one UTC day.

    ``facts`` become the day's ``allocated_costs`` rows and ``details`` its
    ``unallocated_details`` rows, written by the runner in one transaction, so it never has to
    reconstruct attribution. ``conservation_input_usd`` is ``input(day)`` as the engine
    computed it (``contracts/metrics.md``); ``invariants.check_conservation`` recomputes it
    independently instead of trusting it. ``warnings`` are human-readable notes such as
    reconciliation factors outside ``[0.5, 2]``.
    """

    day: date
    facts: list[AllocatedCost]
    details: list[UnallocatedDetail] = Field(default_factory=list)
    conservation_input_usd: Money
    warnings: list[str] = Field(default_factory=list)


class CollectResult(ContractModel):
    """What one collector run did. Returned by ``Collector.collect``."""

    source: Source
    rows_written: int = Field(ge=0)
    days_touched: frozenset[date] = frozenset()
    provisional_days: frozenset[date] = frozenset()


class Spike(ContractModel):
    """A daily cost spike for one model (``budgets.anomaly.detect_spikes``)."""

    day: date
    model: str
    amount_usd: Money
    baseline_usd: Money  # median of the previous window
    ratio: float  # amount / baseline, a ratio (not money)


# =============================================================================
# FOCUS columns (contracts/focus_columns.md)
# =============================================================================

FOCUS_COLUMNS: Final[dict[str, str]] = {
    "BilledCost": "billed_cost",
    "EffectiveCost": "effective_cost",
    "ListCost": "list_cost",
    "BillingCurrency": "billing_currency",
    "ChargePeriodStart": "charge_period_start",
    "ChargePeriodEnd": "charge_period_end",
    "ChargeCategory": "charge_category",
    "ProviderName": "provider",
    "BillingAccountId": "billing_account_id",
    "SubAccountId": "sub_account_id",
    "ServiceName": "service_name",
    "ServiceCategory": "service_category",
    "ResourceId": "resource_id",
    "ResourceName": "resource_name",
    "RegionId": "region_id",
    "SkuId": "sku_id",
    "ConsumedQuantity": "consumed_quantity",
    "ConsumedUnit": "consumed_unit",
    "Tags": "tags",
}
"""Canonical FOCUS column name -> ``CostLineItem`` field."""

FOCUS_REQUIRED_COLUMNS: Final = frozenset(
    {
        "BilledCost",
        "EffectiveCost",
        "ChargePeriodStart",
        "ChargePeriodEnd",
        "ChargeCategory",
        "ProviderName",
        "ServiceName",
    }
)
"""A row missing any of these goes to the dead-letter list."""

FOCUS_COLUMN_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "BilledCost": ("billed_cost",),
    "EffectiveCost": ("effective_cost", "AmortizedCost", "amortized_cost"),
    "ListCost": ("list_cost",),
    "BillingCurrency": ("billing_currency",),
    "ChargePeriodStart": ("charge_period_start",),
    "ChargePeriodEnd": ("charge_period_end",),
    "ChargeCategory": ("charge_category", "ChargeType", "charge_type"),
    "ProviderName": ("provider_name", "ServiceProviderName", "service_provider_name"),
    "BillingAccountId": ("billing_account_id",),
    "SubAccountId": ("sub_account_id",),
    "ServiceName": ("service_name",),
    "ServiceCategory": ("service_category",),
    "ResourceId": ("resource_id",),
    "ResourceName": ("resource_name",),
    "RegionId": ("region_id", "Region", "region"),
    "SkuId": ("sku_id",),
    "ConsumedQuantity": ("consumed_quantity", "UsageQuantity", "usage_quantity"),
    "ConsumedUnit": ("consumed_unit", "UsageUnit", "usage_unit"),
    "Tags": ("tags",),
}
"""Alternative spellings accepted for each canonical column (matched case-insensitively).
Adding a renamed column from a newer FOCUS version is one entry here plus one row in
``contracts/focus_columns.md``; a contract test keeps the two identical."""


# =============================================================================
# REST API responses (contracts/openapi.yaml)
# =============================================================================


class Window(ContractModel):
    """A resolved query window: inclusive UTC days."""

    start: date
    end: date


class DisplayInfo(ContractModel):
    """Display currency echoed back with every money response."""

    currency: DisplayCurrency
    usd_to_display_rate: Rate


class CostGroup(ContractModel):
    """The group-by keys of a cost row. Keys not in ``group_by`` are null."""

    model: str | None = None
    experiment: str | None = None
    team: str | None = None
    stage: str | None = None
    env: str | None = None
    cost_type: CostType | None = None
    source: Source | None = None

    @field_validator("source")
    @classmethod
    def _allocation_source(cls, value: Source | None) -> Source | None:
        if value is not None and value not in ALLOCATION_SOURCES:
            raise ValueError(f"{value!r} cannot be an allocation source")
        return value


class CostRow(CostGroup):
    """One grouped cost amount."""

    amount_usd: Money
    amount_display: DisplayAmount


class CostsResponse(ContractModel):
    """``GET /v1/costs``."""

    window: Window
    group_by: list[GroupByKey]
    display: DisplayInfo
    rows: list[CostRow]
    total_usd: Money  # all cost in the window and filters
    shared_usd: Money  # of which __shared__
    unallocated_usd: Money  # of which __unallocated__
    total_rows: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class TimeseriesPoint(ContractModel):
    day: date
    amount_usd: Money
    amount_display: DisplayAmount


class TimeseriesSeries(CostGroup):
    points: list[TimeseriesPoint]


class TimeseriesResponse(ContractModel):
    """``GET /v1/costs/timeseries``."""

    window: Window
    step: Literal["1d"]
    group_by: list[GroupByKey]
    display: DisplayInfo
    series: list[TimeseriesSeries]


class ModelSummary(ContractModel):
    model: str
    team: str
    mtd_usd: Money
    mtd_display: DisplayAmount
    last_activity: date | None = None


class ModelListResponse(ContractModel):
    """``GET /v1/models``."""

    display: DisplayInfo
    items: list[ModelSummary]
    total_items: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class Breakdown(ContractModel):
    key: str
    amount_usd: Money
    amount_display: DisplayAmount


class ModelDetail(ContractModel):
    """``GET /v1/models/{model}``."""

    model: str
    window: Window
    display: DisplayInfo
    total_usd: Money
    total_display: DisplayAmount
    by_stage: list[Breakdown]
    by_cost_type: list[Breakdown]
    by_experiment: list[Breakdown]
    requests: int | None = Field(default=None, ge=0)
    cost_per_1k_requests_usd: Money | None = None  # null when requests < 100


class ExperimentCost(ContractModel):
    """One experiment's cost and outcome (``v_experiment_cost`` + metric point maths)."""

    model: str
    experiment: str
    team: str
    cost_usd: Money
    cost_display: DisplayAmount
    first_day: date
    last_day: date
    run_count: int = Field(ge=0)
    duration_seconds: float | None = None
    latest_run_id: str | None = None
    metrics: dict[str, float] = Field(default_factory=dict)
    metric_name: str | None = None  # the configured quality metric, e.g. val_auc
    cost_per_metric_point_usd: Money | None = None  # cost / (metric - baseline); null if n/a


class ExperimentListResponse(ContractModel):
    """``GET /v1/experiments``."""

    display: DisplayInfo
    items: list[ExperimentCost]
    total_items: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class BudgetListResponse(ContractModel):
    """``GET /v1/budgets``."""

    items: list[BudgetStatus]


class UnallocatedByReason(ContractModel):
    reason: str
    amount_usd: Money
    amount_display: DisplayAmount


class UnallocatedOffender(ContractModel):
    reason: str
    source: AllocationSource
    namespace: str
    resource: str
    amount_usd: Money
    amount_display: DisplayAmount


class UnallocatedResponse(ContractModel):
    """``GET /v1/unallocated``."""

    window: Window
    display: DisplayInfo
    total_usd: Money  # all cost in the window
    unallocated_usd: Money
    unallocated_ratio: float | None = None  # null when total is zero
    by_reason: list[UnallocatedByReason]
    top_offenders: list[UnallocatedOffender]


class RunTriggerResponse(ContractModel):
    """``POST /v1/runs`` (202 Accepted)."""

    status: Literal["accepted"]
    message: str


class HealthResponse(ContractModel):
    """``GET /healthz``."""

    status: Literal["ok"]


class ReadinessResponse(ContractModel):
    """``GET /readyz``. HTTP 200 when ready, 503 otherwise, same body."""

    status: Literal["ready", "not_ready"]
    database: bool
    last_engine_run_status: EngineRunStatus | None = None
    last_engine_run_finished_at: UtcDatetime | None = None


class ErrorResponse(ContractModel):
    """Error body for 400 / 401 / 404 / 503."""

    detail: str
