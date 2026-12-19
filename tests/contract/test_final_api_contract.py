"""BR-REVIEW-009 residuals: actual serialised responses against the OpenAPI components.

Python and OpenAPI must agree both ways: what the models accept serialises to a valid payload,
and what OpenAPI forbids the models reject.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError

from factories import CONTRACTS
from mlcost import models as m

LARGEST = Decimal("999999999999.999999")


def _validator(schema_name: str) -> Draft202012Validator:
    spec: dict[str, Any] = yaml.safe_load((CONTRACTS / "openapi.yaml").read_text())
    root = {"$ref": f"#/components/schemas/{schema_name}", "components": spec["components"]}
    return Draft202012Validator(root)


def _errors(schema_name: str, payload: object) -> list[str]:
    return [e.message for e in _validator(schema_name).iter_errors(payload)]


WINDOW = m.Window(start="2026-12-01", end="2026-12-02")
DISPLAY = m.DisplayInfo(currency="USD", usd_to_display_rate="1")


def _offender(source: str = "opencost") -> dict[str, Any]:
    return {
        "reason": "missing_label",
        "source": source,
        "namespace": "",
        "resource": "",
        "amount_usd": "1.000000",  # schema-valid, so only the source can fail
        "amount_display": "1.00",
    }


def _model_detail(requests: int | None) -> m.ModelDetail:
    return m.ModelDetail(
        model="m",
        window=WINDOW,
        display=DISPLAY,
        total_usd="1",
        total_display="1",
        by_stage=[],
        by_cost_type=[],
        by_experiment=[],
        requests=requests,
        cost_per_1k_requests_usd=None,
    )


# Built inside each test, so one failing construction does not hide the other cases.
VALID: dict[str, tuple[str, Callable[[], BaseModel]]] = {
    "offender": ("UnallocatedOffender", lambda: m.UnallocatedOffender(**_offender())),
    "nested offender": (
        "UnallocatedResponse",
        lambda: m.UnallocatedResponse(
            window=WINDOW,
            display=DISPLAY,
            total_usd="1",
            unallocated_usd="1",
            by_reason=[],
            top_offenders=[_offender("synthetic"), _offender("gcp_billing")],
        ),
    ),
    "requests zero": ("ModelDetail", lambda: _model_detail(0)),
    "requests null": ("ModelDetail", lambda: _model_detail(None)),
    "largest display": (
        "CostRow",
        lambda: m.CostRow(
            amount_usd=-LARGEST,
            amount_display=m.to_display_amount(-LARGEST, LARGEST),
            source="aws_focus",
        ),
    ),
    "codex boundary display": (
        "Breakdown",
        lambda: m.Breakdown(
            key="train",
            amount_usd=LARGEST,
            amount_display=m.to_display_amount(LARGEST, Decimal("1000001")),
        ),
    ),
}


@pytest.mark.parametrize("case", sorted(VALID))
def test_009_accepted_responses_serialise_to_valid_openapi(case: str) -> None:
    schema, build = VALID[case]
    assert _errors(schema, build().model_dump(mode="json")) == []


@pytest.mark.parametrize(
    ("schema", "payload", "build"),
    [
        ("UnallocatedOffender", _offender("mlflow"), lambda p: m.UnallocatedOffender(**p)),
        ("UnallocatedOffender", _offender("prom_usage"), lambda p: m.UnallocatedOffender(**p)),
        (
            "ModelDetail",
            {**_model_detail(0).model_dump(mode="json"), "requests": -1},
            lambda p: m.ModelDetail(**p),
        ),
    ],
)
def test_009_openapi_and_models_reject_the_same_payloads(
    schema: str, payload: dict[str, Any], build: Any
) -> None:
    assert _errors(schema, payload), "OpenAPI should reject this payload"
    with pytest.raises(ValidationError):
        build(payload)
