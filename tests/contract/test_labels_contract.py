"""contracts/labels.md and the label constants in mlcost.models agree."""

from __future__ import annotations

from contract_parsing import backticked, markdown_table, markdown_value
from mlcost import models as m


def _rows() -> dict[str, list[str]]:
    return {backticked(row[0])[0]: row for row in markdown_table("labels.md", "labels")}


def test_label_keys_and_order() -> None:
    assert tuple(_rows()) == m.LABEL_KEYS


def test_required_keys() -> None:
    required = tuple(key for key, row in _rows().items() if row[1] == "yes")
    assert required == m.REQUIRED_LABEL_KEYS


def test_experiment_required_for_train_and_eval() -> None:
    cell = _rows()["ml-experiment"][1]
    assert all(f"`{stage}`" in cell for stage in m.EXPERIMENT_REQUIRED_STAGES)


def test_stage_values() -> None:
    assert tuple(backticked(_rows()["ml-stage"][3])) == m.STAGES


def test_env_values() -> None:
    assert tuple(backticked(_rows()["ml-env"][3])) == m.ENVS


def test_value_pattern() -> None:
    assert markdown_value("labels.md", "label-value-pattern") == m.LABEL_VALUE_PATTERN


def test_examples_are_valid() -> None:
    rows = _rows()
    for key in ("ml-model", "ml-experiment", "ml-team"):
        assert m.is_valid_label_value(backticked(rows[key][4])[0])
    assert backticked(rows["ml-stage"][4])[0] in m.STAGES
    assert backticked(rows["ml-env"][4])[0] in m.ENVS
