import json
from typing import Any

import pytest
import train


def test_run_tags_carry_the_label_contract_keys() -> None:
    args = train.parse_args(
        ["--model", "fraud-detector", "--experiment", "fraud-gbm-v1", "--algo", "gbm"]
    )
    assert train.run_tags(args) == {
        "ml-model": "fraud-detector",
        "ml-team": "risk",
        "ml-experiment": "fraud-gbm-v1",
        "ml-stage": "train",
    }


def test_team_defaults_from_model_but_can_be_overridden() -> None:
    args = train.parse_args(
        ["--model", "churn-predictor", "--experiment", "e", "--algo", "rf", "--team", "ops"]
    )
    assert train.run_tags(args)["ml-team"] == "ops"


@pytest.mark.parametrize(
    "argv",
    [
        ["--model", "Churn", "--experiment", "e", "--algo", "rf"],
        ["--model", "churn-predictor", "--experiment", "bad_name", "--algo", "rf"],
        ["--model", "churn-predictor", "--experiment", "e", "--algo", "svm"],
        ["--model", "churn-predictor", "--experiment", "e", "--algo", "rf", "--duration", "0"],
    ],
)
def test_invalid_arguments_are_rejected(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        train.parse_args(argv)


def test_rotate_picks_a_real_algorithm() -> None:
    args = train.parse_args(["--model", "reco-ranker", "--experiment", "e", "--algo", "rotate"])
    assert args.algo in ("logreg", "rf", "gbm")


def test_training_without_tracking_runs_for_the_duration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = train.main(
        [
            "--model",
            "churn-predictor",
            "--experiment",
            "e",
            "--algo",
            "logreg",
            "--duration",
            "1",
            "--tracking",
            "off",
        ]
    )
    assert result["epochs"] >= 1 and result["train_seconds"] >= 1.0
    assert 0.7 < result["val_auc"] <= 1.0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["val_auc"] == result["val_auc"] and out["run_id"] is None


class FakeMlflow:
    """Records what the trainer sends to MLflow."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def set_experiment(self, name: str) -> None:
        self.calls.append(("experiment", name))

    def start_run(
        self, run_name: str | None = None, tags: dict[str, str] | None = None
    ) -> "FakeMlflow":
        self.calls.append(("start", (run_name, tags)))
        return self

    def __enter__(self) -> "FakeMlflow":
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append(("end", None))

    @property
    def info(self) -> Any:
        return type("Info", (), {"run_id": "0123456789abcdef0123456789abcdef"})()

    def set_tags(self, tags: dict[str, str]) -> None:
        self.calls.append(("tags", tags))

    def log_params(self, params: dict[str, Any]) -> None:
        self.calls.append(("params", params))

    def log_metric(self, key: str, value: float, step: int | None = None) -> None:
        self.calls.append(("metric", (key, value, step)))

    def log_dict(self, data: dict[str, Any], name: str) -> None:
        self.calls.append(("artifact", name))


def test_mlflow_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeMlflow()
    monkeypatch.setattr(train, "_mlflow", lambda: fake)
    result = train.main(
        [
            "--model",
            "reco-ranker",
            "--experiment",
            "reco-rf-v1",
            "--algo",
            "rf",
            "--duration",
            "1",
            "--tracking",
            "mlflow",
        ]
    )
    kinds = dict(fake.calls)
    assert kinds["experiment"] == "reco-rf-v1"
    _name, tags = kinds["start"]
    assert tags["ml-model"] == "reco-ranker" and tags["ml-team"] == "growth"
    assert tags["ml-experiment"] == "reco-rf-v1" and tags["ml-stage"] == "train"
    assert kinds["tags"] == tags  # set again so a pre-created run carries them too
    assert kinds["params"]["algo"] == "rf"
    metrics = [v for k, v in fake.calls if k == "metric"]
    assert ("val_auc", result["val_auc"], None) in metrics
    assert ("artifact", "model_summary.json") in fake.calls
    assert result["run_id"] == "0123456789abcdef0123456789abcdef"
