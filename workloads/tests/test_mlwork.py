import numpy as np
import pytest
from mlwork import ALGOS, MODELS, build_estimator, make_dataset, validation_auc


def test_three_models_two_teams() -> None:
    assert {name: spec.team for name, spec in MODELS.items()} == {
        "churn-predictor": "growth",
        "fraud-detector": "risk",
        "reco-ranker": "growth",
    }


@pytest.mark.parametrize("model", sorted(MODELS))
def test_dataset_is_deterministic_and_split(model: str) -> None:
    a = make_dataset(model)
    b = make_dataset(model)
    for left, right in zip(a, b, strict=True):
        np.testing.assert_array_equal(left, right)
    x_train, x_val, y_train, y_val = a
    assert x_train.shape[1] == x_val.shape[1] == MODELS[model].n_features
    assert len(x_val) > 0 and set(np.unique(y_train)) == {0, 1} == set(np.unique(y_val))


def test_unknown_model_gets_a_default_dataset() -> None:
    x_train, _x_val, _y_train, _y_val = make_dataset("scratch")
    assert x_train.shape[1] > 0


@pytest.mark.parametrize("algo", ALGOS)
def test_each_algorithm_learns_something_real(algo: str) -> None:
    x_train, x_val, y_train, y_val = make_dataset("churn-predictor")
    estimator = build_estimator(algo, seed=0).fit(x_train, y_train)
    auc = validation_auc(estimator, x_val, y_val)
    assert 0.7 < auc <= 1.0


def test_unknown_algorithm_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown algorithm"):
        build_estimator("svm", seed=0)
