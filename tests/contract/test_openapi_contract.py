"""contracts/openapi.yaml is well formed and mirrors the API models in mlcost.models."""

from __future__ import annotations

import re
from functools import cache
from typing import Any

import pytest
import yaml
from pydantic import BaseModel

from factories import CONTRACTS
from mlcost import models as m

PLAN_ENDPOINTS = {
    ("get", "/healthz"),
    ("get", "/readyz"),
    ("get", "/v1/costs"),
    ("get", "/v1/costs/timeseries"),
    ("get", "/v1/models"),
    ("get", "/v1/models/{model}"),
    ("get", "/v1/experiments"),
    ("get", "/v1/budgets"),
    ("get", "/v1/budgets/{id}"),
    ("get", "/v1/unallocated"),
    ("post", "/v1/runs"),
    ("get", "/metrics"),
}

SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "Window": m.Window,
    "DisplayInfo": m.DisplayInfo,
    "CostRow": m.CostRow,
    "CostsResponse": m.CostsResponse,
    "TimeseriesPoint": m.TimeseriesPoint,
    "TimeseriesSeries": m.TimeseriesSeries,
    "TimeseriesResponse": m.TimeseriesResponse,
    "ModelSummary": m.ModelSummary,
    "ModelListResponse": m.ModelListResponse,
    "Breakdown": m.Breakdown,
    "ModelDetail": m.ModelDetail,
    "ExperimentCost": m.ExperimentCost,
    "ExperimentListResponse": m.ExperimentListResponse,
    "Budget": m.Budget,
    "BudgetStatus": m.BudgetStatus,
    "BudgetListResponse": m.BudgetListResponse,
    "UnallocatedByReason": m.UnallocatedByReason,
    "UnallocatedOffender": m.UnallocatedOffender,
    "UnallocatedResponse": m.UnallocatedResponse,
    "RunTriggerResponse": m.RunTriggerResponse,
    "HealthResponse": m.HealthResponse,
    "ReadinessResponse": m.ReadinessResponse,
    "ErrorResponse": m.ErrorResponse,
}
ENUMS: dict[str, list[str]] = {
    "CostType": [c.value for c in m.CostType],
    "AllocationSource": sorted(s.value for s in m.ALLOCATION_SOURCES),
    "GroupByKey": [g.value for g in m.GroupByKey],
    "Stage": list(m.STAGES),
    "Env": list(m.ENVS),
    "DisplayCurrency": [c.value for c in m.DisplayCurrency],
    "ScopeType": [s.value for s in m.ScopeType],
    "Channel": [c.value for c in m.Channel],
    "EngineRunStatus": [s.value for s in m.EngineRunStatus],
}
DECIMAL_KINDS = {
    m.MONEY_JSON_PATTERN: {"Money", "Rate"},  # Rate shares the money pattern
    m.BUDGET_JSON_PATTERN: {"BudgetAmount"},
    m.DISPLAY_JSON_PATTERN: {"DisplayAmount"},
}


@cache
def spec() -> dict[str, Any]:
    loaded = yaml.safe_load((CONTRACTS / "openapi.yaml").read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def schemas() -> dict[str, Any]:
    result: dict[str, Any] = spec()["components"]["schemas"]
    return result


def test_openapi_version() -> None:
    assert spec()["openapi"].startswith("3.1")


def test_every_plan_endpoint_exists() -> None:
    present = {(method, path) for path, ops in spec()["paths"].items() for method in ops}
    assert present >= PLAN_ENDPOINTS


def test_every_ref_resolves() -> None:
    refs = re.findall(r'\$ref: "#/([^"]+)"', (CONTRACTS / "openapi.yaml").read_text())
    assert refs
    for ref in refs:
        node: Any = spec()
        for part in ref.split("/"):
            assert part in node, f"unresolved $ref #/{ref}"
            node = node[part]


def test_operation_ids_are_unique() -> None:
    ids = [op["operationId"] for ops in spec()["paths"].values() for op in ops.values()]
    assert len(ids) == len(set(ids))


def test_admin_endpoint_requires_the_token() -> None:
    assert spec()["paths"]["/v1/runs"]["post"]["security"] == [{"AdminToken": []}]
    scheme = spec()["components"]["securitySchemes"]["AdminToken"]
    assert scheme == {"type": "apiKey", "in": "header", "name": "X-Admin-Token"}


def test_every_api_model_has_a_schema_and_vice_versa() -> None:
    objects = {name for name, s in schemas().items() if s.get("type") == "object"}
    assert objects - {"ValidationErrorResponse"} == set(SCHEMA_MODELS)


@pytest.mark.parametrize("name", sorted(SCHEMA_MODELS))
def test_schema_properties_equal_model_fields(name: str) -> None:
    schema = schemas()[name]
    model = SCHEMA_MODELS[name]
    assert set(schema["properties"]) == set(model.model_fields)
    # Responses always include every key (null when absent), so every property is required.
    assert set(schema["required"]) == set(schema["properties"])
    assert schema.get("additionalProperties") is False


def _decimal_kind(prop: dict[str, Any]) -> str | None:
    """Which decimal component an OpenAPI property refers to, if any."""
    candidates = [prop, *prop.get("anyOf", [])]
    for candidate in candidates:
        ref = candidate.get("$ref", "")
        if ref.startswith("#/components/schemas/"):
            target = ref.rsplit("/", 1)[1]
            if schemas()[target].get("format") == "decimal":
                return target
    return None


def _model_decimal_patterns(model: type[BaseModel]) -> dict[str, str | None]:
    js = model.model_json_schema(mode="serialization")
    result: dict[str, str | None] = {}
    for field, prop in js["properties"].items():
        options = [prop, *prop.get("anyOf", [])]
        patterns = [o.get("pattern") for o in options if o.get("format") == "decimal"]
        result[field] = patterns[0] if patterns else None
    return result


@pytest.mark.parametrize("name", sorted(SCHEMA_MODELS))
def test_money_fields_use_the_matching_decimal_schema(name: str) -> None:
    props = schemas()[name]["properties"]
    for field, pattern in _model_decimal_patterns(SCHEMA_MODELS[name]).items():
        kind = _decimal_kind(props[field])
        if pattern is None:
            assert kind is None, f"{name}.{field} is not a decimal in the model"
        else:
            assert kind in DECIMAL_KINDS[pattern], f"{name}.{field}: {kind} vs {pattern}"


def test_decimal_patterns_equal_the_python_patterns() -> None:
    assert schemas()["Money"]["pattern"] == m.MONEY_JSON_PATTERN
    assert schemas()["Rate"]["pattern"] == m.MONEY_JSON_PATTERN
    assert schemas()["BudgetAmount"]["pattern"] == m.BUDGET_JSON_PATTERN
    assert schemas()["DisplayAmount"]["pattern"] == m.DISPLAY_JSON_PATTERN
    for name in ("Money", "Rate", "BudgetAmount", "DisplayAmount"):
        assert schemas()[name]["type"] == "string", "money must never be a JSON number"


def test_no_money_field_is_a_json_number() -> None:
    for name, schema in schemas().items():
        for field, prop in schema.get("properties", {}).items():
            if field.endswith(("_usd", "_display")):
                assert prop.get("type") not in ("number", "integer"), f"{name}.{field}"


@pytest.mark.parametrize("name", sorted(ENUMS))
def test_enums_equal_python(name: str) -> None:
    assert sorted(schemas()[name]["enum"]) == sorted(ENUMS[name])


def test_label_value_pattern() -> None:
    assert schemas()["LabelValue"]["pattern"] == m.LABEL_VALUE_PATTERN


def test_group_by_pattern_accepts_exactly_the_allow_list() -> None:
    pattern = spec()["components"]["parameters"]["GroupBy"]["schema"]["pattern"]
    keys = [g.value for g in m.GroupByKey]
    assert re.fullmatch(pattern, ",".join(keys))
    assert re.fullmatch(pattern, "model,stage")
    for bad in ("", "pod", "model,", "model;drop", "run_id"):
        assert not re.fullmatch(pattern, bad), bad


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("today", True),
        ("yesterday", True),
        ("mtd", True),
        ("7d", True),
        ("30d", True),
        ("2026-12-01,2026-12-15", True),
        ("0d", False),
        ("7", False),
        ("last-week", False),
        ("2026-12-01", False),
    ],
)
def test_window_syntax(value: str, ok: bool) -> None:
    pattern = schemas()["WindowSpec"]["pattern"]
    assert bool(re.fullmatch(pattern, value)) is ok
