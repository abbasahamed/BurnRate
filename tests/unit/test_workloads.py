"""Task 1.2: the workload generator and manifests follow contracts/labels.md."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from mlcost.models import (
    ENVS,
    EXPERIMENT_REQUIRED_STAGES,
    LABEL_KEYS,
    LABEL_VALUE_PATTERN,
    REQUIRED_LABEL_KEYS,
    STAGES,
)

ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = ROOT / "workloads" / "manifests"
spec = importlib.util.spec_from_file_location("generate", ROOT / "workloads" / "generate.py")
assert spec and spec.loader
generate = importlib.util.module_from_spec(spec)
sys.modules["generate"] = generate  # dataclasses look the module up
spec.loader.exec_module(generate)

DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


def pod_template(doc: dict[str, Any]) -> dict[str, Any]:
    if doc["kind"] == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]
    return doc["spec"]["template"]


def assert_contract_labels(labels: dict[str, str]) -> None:
    for key in REQUIRED_LABEL_KEYS:
        assert re.fullmatch(LABEL_VALUE_PATTERN, labels[key]) or key == "ml-stage"
    assert labels["ml-stage"] in STAGES
    if labels["ml-stage"] in EXPERIMENT_REQUIRED_STAGES:
        assert re.fullmatch(LABEL_VALUE_PATTERN, labels["ml-experiment"])
    if "ml-env" in labels:
        assert labels["ml-env"] in ENVS


def workload_docs() -> list[dict[str, Any]]:
    docs = []
    for path in sorted(MANIFESTS.glob("*.yaml")):
        docs += [d for d in yaml.safe_load_all(path.read_text()) if d]
    return docs


def test_manifests_cover_every_required_kind() -> None:
    kinds = {(d["kind"], d["metadata"]["namespace"]) for d in workload_docs()}
    assert {
        ("Job", "ml-train"),
        ("CronJob", "ml-train"),
        ("Deployment", "ml-serve"),
        ("Service", "ml-serve"),
        ("ServiceMonitor", "ml-serve"),
        ("Job", "ml-sandbox"),
    } <= kinds


@pytest.mark.parametrize(
    "doc",
    [d for d in workload_docs() if d["kind"] in {"Job", "CronJob", "Deployment"}],
    ids=lambda d: f"{d['kind']}-{d['metadata']['name']}",
)
def test_pod_templates_follow_the_label_contract_and_placement(doc: dict[str, Any]) -> None:
    template = pod_template(doc)
    labels = template["metadata"]["labels"]
    namespace = doc["metadata"]["namespace"]
    container = template["spec"]["containers"][0]
    assert container["resources"]["requests"]["cpu"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert template["spec"]["securityContext"]["runAsNonRoot"] is True
    if namespace == "ml-sandbox":
        assert not set(labels) & set(LABEL_KEYS), "the sandbox Job must stay unlabelled"
        return
    assert_contract_labels(labels)
    pool = {"ml-train": "train", "ml-serve": "serve"}[namespace]
    assert template["spec"]["nodeSelector"] == {"kind.mlcost/pool": pool}
    assert {"ml-train": "train", "ml-serve": "serve"}[namespace] == labels["ml-stage"]


def test_three_models_two_teams_are_served() -> None:
    served = {
        pod_template(d)["metadata"]["labels"]["ml-model"]: pod_template(d)["metadata"]["labels"][
            "ml-team"
        ]
        for d in workload_docs()
        if d["kind"] == "Deployment"
    }
    assert (
        served
        == generate.TEAMS
        == {
            "churn-predictor": "growth",
            "fraud-detector": "risk",
            "reco-ranker": "growth",
        }
    )


def test_service_monitor_is_picked_up_by_prometheus() -> None:
    monitor = next(d for d in workload_docs() if d["kind"] == "ServiceMonitor")
    assert monitor["metadata"]["labels"]["release"] == "kube-prometheus-stack"
    services = [d for d in workload_docs() if d["kind"] == "Service"]
    selector = monitor["spec"]["selector"]["matchLabels"]
    assert len(services) == 3
    assert all(selector.items() <= s["metadata"]["labels"].items() for s in services)
    assert monitor["spec"]["endpoints"][0]["port"] == "http"


def test_plan_is_deterministic_and_covers_every_model() -> None:
    plan = generate.plan_experiments(12, seed=7, min_duration=30, max_duration=240)
    assert plan == generate.plan_experiments(12, seed=7, min_duration=30, max_duration=240)
    assert len(plan) == 12
    assert {p.model for p in plan} == set(generate.TEAMS)
    assert {p.algo for p in plan} == {"logreg", "rf", "gbm"}
    assert all(30 <= p.duration <= 240 for p in plan)
    assert all(re.fullmatch(LABEL_VALUE_PATTERN, p.experiment) for p in plan)


def test_training_jobs_last_long_enough_for_opencost() -> None:
    # OpenCost queries Prometheus at PROMETHEUS_QUERY_RESOLUTION_SECONDS (300 on kind-mlcost), so
    # a Pod shorter than one sample may be missed or rounded up; span several samples instead.
    resolution = generate.OPENCOST_RESOLUTION_S
    assert resolution <= generate.MIN_DURATION_S
    job = next(d for d in workload_docs() if d["metadata"]["name"] == "train-churn-predictor-rf")
    assert job["spec"]["activeDeadlineSeconds"] >= generate.MAX_DURATION_S + 300

    cron = next(d for d in workload_docs() if d["kind"] == "CronJob")
    job_spec = cron["spec"]["jobTemplate"]["spec"]
    args = job_spec["template"]["spec"]["containers"][0]["args"]
    duration = int(args[args.index("--duration") + 1])
    assert resolution <= duration < job_spec["activeDeadlineSeconds"]
    assert duration + 300 <= 20 * 60  # finishes before the next */20 run


@pytest.mark.parametrize("run_id", [None, "0123456789abcdef0123456789abcdef"])
def test_rendered_job_labels_args_and_resources(run_id: str | None) -> None:
    planned = generate.Planned(index=11, model="fraud-detector", algo="gbm", duration=95, seed=3)
    job = generate.render_job(planned, run_id=run_id, suffix="ab12")
    template = job["spec"]["template"]
    labels = template["metadata"]["labels"]
    assert_contract_labels(labels)
    assert DNS_LABEL.fullmatch(job["metadata"]["name"])
    assert labels["ml-model"] == "fraud-detector" and labels["ml-team"] == "risk"
    assert labels["ml-experiment"] == "fraud-detector-gbm" == planned.experiment
    container = template["spec"]["containers"][0]
    args = container["args"]
    assert args[args.index("--experiment") + 1] == "fraud-detector-gbm"
    assert args[args.index("--duration") + 1] == "95"
    assert container["resources"]["requests"]["cpu"] == "1500m"
    env = {e["name"]: e["value"] for e in container["env"]}
    if run_id:
        assert labels["ml-run-id"] == run_id and env["MLFLOW_RUN_ID"] == run_id
    else:
        assert "ml-run-id" not in labels and "MLFLOW_RUN_ID" not in env
    assert job["metadata"]["labels"]["burnrate.io/launched-by"] == "generate"


@pytest.mark.parametrize(
    ("text", "seconds"), [("90", 90), ("45s", 45), ("20m", 1200), ("2h", 7200), ("1h30m", 5400)]
)
def test_durations(text: str, seconds: int) -> None:
    assert generate.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "0", "-5m", "3d"])
def test_bad_durations(text: str) -> None:
    with pytest.raises(ValueError):
        generate.parse_duration(text)


def test_traffic_rate_varies_but_stays_bounded() -> None:
    rates = [generate.traffic_rate(2.0, 1.5, t) for t in range(0, 600, 5)]
    assert min(rates) >= 0.5 * 2.0 * 1.5 - 1e-9
    assert max(rates) <= 1.5 * 2.0 * 1.5 + 1e-9
    assert max(rates) - min(rates) > 1.0


def test_kubectl_always_names_the_context() -> None:
    assert generate.kubectl_cmd("kind-mlcost", "get", "pods")[:3] == [
        "kubectl",
        "--context",
        "kind-mlcost",
    ]
