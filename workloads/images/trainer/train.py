"""BurnRate sample trainer (task 1.2).

Trains one scikit-learn model on its synthetic dataset for about ``--duration`` seconds of
real CPU work, logs params, ``val_auc`` and the ml-* tags to MLflow, and prints a JSON line
with the run id and metrics.

    python train.py --model churn-predictor --experiment churn-rf-v1 --algo rf --duration 60
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from typing import Any

import numpy as np
from mlwork import ALGOS, LABEL_VALUE_PATTERN, MODELS, build_estimator, make_dataset, validation_auc


def _label_value(text: str) -> str:
    if not LABEL_VALUE_PATTERN.fullmatch(text):
        raise argparse.ArgumentTypeError(
            f"{text!r} breaks the label value pattern (contracts/labels.md)"
        )
    return text


def _duration(text: str) -> float:
    value = float(text)
    if not 0 < value <= 3600:
        raise argparse.ArgumentTypeError("duration must be between 0 and 3600 seconds")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", required=True, type=_label_value)
    parser.add_argument("--team", type=_label_value, help="default: the model's team")
    parser.add_argument("--experiment", required=True, type=_label_value)
    parser.add_argument("--algo", required=True, choices=(*ALGOS, "rotate"))
    parser.add_argument("--duration", type=_duration, default=60.0, help="seconds of training")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--tracking", choices=("mlflow", "off"), default="mlflow")
    args = parser.parse_args(argv)
    if args.algo == "rotate":  # scheduled runs cycle through the algorithms
        args.algo = ALGOS[int(time.time() // 1200) % len(ALGOS)]
    if args.team is None:
        args.team = MODELS[args.model].team if args.model in MODELS else "unknown"
    return args


def run_tags(args: argparse.Namespace) -> dict[str, str]:
    """MLflow run tags, with the same keys as the pod labels (contracts/labels.md)."""
    return {
        "ml-model": args.model,
        "ml-team": args.team,
        "ml-experiment": args.experiment,
        "ml-stage": "train",
    }


def hyperparameters(algo: str, seed: int) -> dict[str, int | float]:
    rng = np.random.default_rng(seed)
    if algo == "logreg":
        return {"alpha": round(float(10 ** rng.uniform(-1, 2)), 4)}
    if algo == "rf":
        return {"n_estimators": int(rng.integers(100, 300)), "max_depth": int(rng.integers(4, 14))}
    return {
        "max_iter": int(rng.integers(100, 300)),
        "learning_rate": round(float(rng.uniform(0.03, 0.3)), 4),
    }


def train(args: argparse.Namespace, log_epoch: Any = None) -> dict[str, Any]:
    """Fit, then keep refitting on bootstrap resamples until the time budget is spent."""
    x_train, x_val, y_train, y_val = make_dataset(args.model)
    params = hyperparameters(args.algo, args.seed)
    rng = np.random.default_rng(args.seed)
    start = time.monotonic()
    epochs = 0
    while True:
        index = rng.integers(0, len(x_train), len(x_train)) if epochs else np.arange(len(x_train))
        estimator = build_estimator(args.algo, seed=args.seed + epochs, **params)
        estimator.fit(x_train[index], y_train[index])
        epochs += 1
        if log_epoch is not None:
            log_epoch(epochs, validation_auc(estimator, x_val, y_val))
        if time.monotonic() - start >= args.duration:
            break
    final = build_estimator(args.algo, seed=args.seed, **params).fit(x_train, y_train)
    return {
        "params": params,
        "epochs": epochs,
        "train_seconds": round(time.monotonic() - start, 3),
        "val_auc": round(validation_auc(final, x_val, y_val), 6),
        "n_train": int(len(x_train)),
        "n_val": int(len(x_val)),
        "n_features": int(x_train.shape[1]),
    }


def _mlflow() -> Any:
    import mlflow  # imported lazily: --tracking off needs no MLflow client

    return mlflow


def main(argv: list[str] | None = None) -> dict[str, Any]:
    args = parse_args(argv)
    run_id = None
    if args.tracking == "off":
        result = train(args)
    else:
        mlflow = _mlflow()
        mlflow.set_experiment(args.experiment)
        run_name = f"{args.algo}-{args.seed}"
        # MLFLOW_RUN_ID (set when the launcher pre-created the run) makes start_run resume it.
        with mlflow.start_run(run_name=run_name, tags=run_tags(args)) as run:
            run_id = run.info.run_id
            mlflow.set_tags(run_tags(args))  # also on a run pre-created by generate.py
            result = train(
                args, lambda step, auc: mlflow.log_metric("epoch_val_auc", auc, step=step)
            )
            mlflow.log_params(
                {
                    "algo": args.algo,
                    "duration_target_s": args.duration,
                    "seed": args.seed,
                    **{f"hp_{k}": v for k, v in result["params"].items()},
                    "n_train": result["n_train"],
                    "n_features": result["n_features"],
                }
            )
            mlflow.log_metric("val_auc", result["val_auc"])
            mlflow.log_metric("train_seconds", result["train_seconds"])
            mlflow.log_metric("epochs", result["epochs"])
            mlflow.log_dict(
                {
                    "model": args.model,
                    "algo": args.algo,
                    "params": result["params"],
                    "val_auc": result["val_auc"],
                    "python": platform.python_version(),
                    "machine": platform.machine(),
                    "pod": os.environ.get("HOSTNAME", ""),
                },
                "model_summary.json",
            )
    result["run_id"] = run_id
    line = {k: result[k] for k in ("run_id", "val_auc", "epochs", "train_seconds")}
    print(
        json.dumps({"model": args.model, "experiment": args.experiment, "algo": args.algo, **line})
    )
    return result


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
