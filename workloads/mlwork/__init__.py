"""Shared model code for the BurnRate sample workloads (task 1.2).

Both images use it: the trainer to fit and evaluate models, and the inference server to
rebuild its model deterministically at start-up. Nothing is ever unpickled.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import numpy as np
from sklearn.datasets import make_classification
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

# contracts/labels.md, exactly.
LABEL_VALUE_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
ALGOS = ("logreg", "rf", "gbm")


@dataclass(frozen=True)
class ModelSpec:
    """A sample model: its owning team and the synthetic dataset it learns."""

    team: str
    n_features: int
    n_informative: int
    positive_rate: float
    class_sep: float
    seed: int


MODELS: dict[str, ModelSpec] = {
    "churn-predictor": ModelSpec("growth", 12, 6, 0.20, 0.8, 11),
    "fraud-detector": ModelSpec("risk", 20, 8, 0.08, 1.0, 23),
    "reco-ranker": ModelSpec("growth", 16, 10, 0.35, 0.6, 37),
}
DEFAULT_SPEC = ModelSpec("unknown", 10, 5, 0.30, 0.8, 99)

Dataset = tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]


def make_dataset(model: str, n_samples: int = 4000) -> Dataset:
    """A deterministic train/validation split for ``model`` (unknown names get a default)."""
    spec = MODELS.get(model, DEFAULT_SPEC)
    x, y = make_classification(
        n_samples=n_samples,
        n_features=spec.n_features,
        n_informative=spec.n_informative,
        n_redundant=2,
        weights=[1 - spec.positive_rate],
        class_sep=spec.class_sep,
        flip_y=0.02,
        random_state=spec.seed,
    )
    x_train, x_val, y_train, y_val = train_test_split(
        x, y, test_size=0.25, stratify=y, random_state=spec.seed
    )
    return x_train, x_val, y_train, y_val


def build_estimator(algo: str, seed: int, **params: float) -> Any:
    """An unfitted single-threaded estimator for ``algo`` (logreg, rf or gbm)."""
    if algo == "logreg":
        return make_pipeline(
            StandardScaler(),
            LogisticRegression(alpha=float(params.get("alpha", 1.0)), max_iter=1000),
        )
    if algo == "rf":
        return RandomForestClassifier(
            n_estimators=int(params.get("n_estimators", 200)),
            max_depth=int(params.get("max_depth", 10)),
            n_jobs=1,
            random_state=seed,
        )
    if algo == "gbm":
        return HistGradientBoostingClassifier(
            max_iter=int(params.get("max_iter", 200)),
            learning_rate=float(params.get("learning_rate", 0.1)),
            random_state=seed,
        )
    raise ValueError(f"unknown algorithm {algo!r}: use one of {', '.join(ALGOS)}")


def validation_auc(estimator: Any, x_val: np.ndarray, y_val: np.ndarray) -> float:
    """ROC AUC of a fitted estimator on the validation split."""
    return float(roc_auc_score(y_val, estimator.predict_proba(x_val)[:, 1]))
