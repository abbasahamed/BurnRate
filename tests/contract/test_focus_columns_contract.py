"""contracts/focus_columns.md and the FOCUS constants in mlcost.models agree."""

from __future__ import annotations

from contract_parsing import backticked, markdown_table
from mlcost import models as m

TASK_0_1_COLUMNS = [
    "BilledCost",
    "EffectiveCost",
    "ListCost",
    "BillingCurrency",
    "ChargePeriodStart",
    "ChargePeriodEnd",
    "ChargeCategory",
    "ProviderName",
    "BillingAccountId",
    "SubAccountId",
    "ServiceName",
    "ServiceCategory",
    "ResourceId",
    "ResourceName",
    "RegionId",
    "SkuId",
    "ConsumedQuantity",
    "ConsumedUnit",
    "Tags",
]


def _rows() -> list[list[str]]:
    return markdown_table("focus_columns.md", "focus-columns")


def test_columns_are_exactly_the_task_0_1_list() -> None:
    assert [backticked(row[0])[0] for row in _rows()] == TASK_0_1_COLUMNS
    assert list(m.FOCUS_COLUMNS) == TASK_0_1_COLUMNS


def test_field_map_matches_and_points_at_real_fields() -> None:
    doc = {backticked(r[0])[0]: backticked(r[1])[0] for r in _rows()}
    assert doc == m.FOCUS_COLUMNS
    assert set(m.FOCUS_COLUMNS.values()) <= set(m.CostLineItem.model_fields)


def test_required_columns_match_the_model() -> None:
    doc = {backticked(r[0])[0] for r in _rows() if r[3] == "yes"}
    assert doc == m.FOCUS_REQUIRED_COLUMNS
    required_fields = {
        name for name, field in m.CostLineItem.model_fields.items() if field.is_required()
    }
    from_focus = {m.FOCUS_COLUMNS[c] for c in m.FOCUS_REQUIRED_COLUMNS}
    assert from_focus == required_fields - {"source", "row_hash"}


def test_alias_table_matches_the_code() -> None:
    doc = {backticked(r[0])[0]: tuple(backticked(r[4])) for r in _rows()}
    assert doc == m.FOCUS_COLUMN_ALIASES


def test_aliases_are_unambiguous_case_insensitively() -> None:
    seen: dict[str, str] = {}
    for canonical, aliases in m.FOCUS_COLUMN_ALIASES.items():
        for name in (canonical, *aliases):
            key = name.lower()
            assert seen.get(key, canonical) == canonical, f"{name} maps to two columns"
            seen[key] = canonical
