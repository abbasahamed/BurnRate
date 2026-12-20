"""BurnRate sample workload generator (task 1.2).

Builds the workload images and loads them into kind, deploys MLflow and the sample
workloads, launches a configurable mix of training experiments, and sends controlled
inference traffic. Every kubectl call names the context explicitly (default kind-mlcost).

    uv run python workloads/generate.py images
    uv run python workloads/generate.py deploy
    uv run python workloads/generate.py seed --experiments 12 --over 2h --max-parallel 2
    uv run python workloads/generate.py traffic --duration 30m --rps 2
    uv run python workloads/generate.py render --experiments 3      # print, apply nothing
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import random
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = ROOT / "workloads"
MANIFESTS = WORKLOADS / "manifests"
MLFLOW_MANIFEST = ROOT / "deploy" / "platform" / "mlflow.yaml"
# OpenCost on kind-mlcost samples Prometheus every 300 s (PROMETHEUS_QUERY_RESOLUTION_SECONDS).
# A training pod shorter than one sample is never costed, so experiments run 6 to 15 minutes.
OPENCOST_RESOLUTION_S = 300
MIN_DURATION_S = 360
MAX_DURATION_S = 900
IMAGES = {"trainer": "burnrate-trainer:0.1.0", "inference": "burnrate-inference:0.1.0"}

TEAMS = {"churn-predictor": "growth", "fraud-detector": "risk", "reco-ranker": "growth"}
ALGOS = ("logreg", "rf", "gbm")
# CPU request per model's training pods, and the matching thread count for OpenMP.
TRAIN_CPU = {
    "churn-predictor": ("1000m", 1),
    "fraud-detector": ("1500m", 2),
    "reco-ranker": ("1000m", 1),
}
# Relative inference traffic per model, so request counts (and unit costs) differ.
TRAFFIC_WEIGHT = {"churn-predictor": 1.0, "fraud-detector": 1.5, "reco-ranker": 0.6}


# ---------------------------------------------------------------------------- helpers


def parse_duration(text: str) -> int:
    """Seconds from '90', '45s', '20m', '2h' or '1h30m'."""
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?", text.strip())
    if not text.strip() or not match:
        raise ValueError(f"bad duration {text!r}: use for example 90, 45s, 20m, 2h or 1h30m")
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    if total <= 0:
        raise ValueError(f"duration {text!r} must be positive")
    return total


def kubectl_cmd(context: str, *args: str) -> list[str]:
    return ["kubectl", "--context", context, *args]


def kubectl(context: str, *args: str, stdin: str | None = None, check: bool = True) -> str:
    result = subprocess.run(
        kubectl_cmd(context, *args), input=stdin, capture_output=True, text=True, check=False
    )
    if check and result.returncode:
        raise SystemExit(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def run(*command: str) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, check=True)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def port_forward(context: str, namespace: str, service: str, port: int) -> Iterator[str]:
    """Forward a Service to a free local port; yields the base URL."""
    local = free_port()
    process = subprocess.Popen(
        kubectl_cmd(context, "-n", namespace, "port-forward", f"svc/{service}", f"{local}:{port}"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(50):
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", local)) == 0:
                    break
            if process.poll() is not None:
                raise SystemExit(f"port-forward to {service} failed")
            time.sleep(0.2)
        yield f"http://127.0.0.1:{local}"
    finally:
        process.terminate()
        process.wait(timeout=10)


def http_json(url: str, payload: dict[str, Any] | None = None, timeout: float = 10) -> Any:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


# ---------------------------------------------------------------------------- experiments


@dataclass(frozen=True)
class Planned:
    index: int
    model: str
    algo: str
    duration: int
    seed: int

    @property
    def experiment(self) -> str:
        """MLflow experiment name, also the ml-experiment label: one per model and algorithm."""
        return f"{self.model}-{self.algo}"

    @property
    def team(self) -> str:
        return TEAMS[self.model]


def plan_experiments(count: int, seed: int, min_duration: int, max_duration: int) -> list[Planned]:
    """A deterministic mix that cycles through every model and algorithm."""
    rng = random.Random(seed)
    models = sorted(TEAMS)
    return [
        Planned(
            index=i,
            model=models[i % len(models)],
            algo=ALGOS[(i // len(models)) % len(ALGOS)],
            duration=rng.randint(min_duration, max_duration),
            seed=rng.randint(0, 10_000),
        )
        for i in range(count)
    ]


def render_job(planned: Planned, run_id: str | None, suffix: str) -> dict[str, Any]:
    """A training Job from manifests/train-job.yaml, filled in for one planned experiment."""
    job: dict[str, Any] = copy.deepcopy(yaml.safe_load((MANIFESTS / "train-job.yaml").read_text()))
    name = f"train-{planned.model}-{planned.algo}-{planned.index:03d}-{suffix}"
    job["metadata"]["name"] = name
    job["metadata"]["labels"]["burnrate.io/launched-by"] = "generate"
    template = job["spec"]["template"]
    labels = template["metadata"]["labels"]
    labels.update(
        {"ml-model": planned.model, "ml-team": planned.team, "ml-experiment": planned.experiment}
    )
    container = template["spec"]["containers"][0]
    container["args"] = [
        "--model", planned.model,
        "--team", planned.team,
        "--experiment", planned.experiment,
        "--algo", planned.algo,
        "--duration", str(planned.duration),
        "--seed", str(planned.seed),
    ]  # fmt: skip
    cpu, threads = TRAIN_CPU[planned.model]
    container["resources"]["requests"]["cpu"] = cpu
    container["resources"]["limits"]["cpu"] = cpu
    env = [e for e in container["env"] if e["name"] not in {"OMP_NUM_THREADS", "MLFLOW_RUN_ID"}]
    env.append({"name": "OMP_NUM_THREADS", "value": str(threads)})
    if run_id:
        labels["ml-run-id"] = run_id
        env.append({"name": "MLFLOW_RUN_ID", "value": run_id})
    container["env"] = env
    return job


class MlflowRuns:
    """Pre-creates MLflow runs over the REST API so Jobs can carry ml-run-id."""

    def __init__(self, base_url: str) -> None:
        self.api = f"{base_url}/api/2.0/mlflow"
        self.experiments: dict[str, str] = {}

    def experiment_id(self, name: str) -> str:
        if name not in self.experiments:
            try:
                found = http_json(f"{self.api}/experiments/get-by-name?experiment_name={name}")
                self.experiments[name] = found["experiment"]["experiment_id"]
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                created = http_json(f"{self.api}/experiments/create", {"name": name})
                self.experiments[name] = created["experiment_id"]
        return self.experiments[name]

    def create(self, planned: Planned) -> str:
        tags = {
            "ml-model": planned.model,
            "ml-team": planned.team,
            "ml-experiment": planned.experiment,
            "ml-stage": "train",
            "mlflow.runName": f"{planned.algo}-{planned.seed}",
        }
        body = {
            "experiment_id": self.experiment_id(planned.experiment),
            "run_name": f"{planned.algo}-{planned.seed}",
            "start_time": int(time.time() * 1000),
            "tags": [{"key": k, "value": v} for k, v in tags.items()],
        }
        return str(http_json(f"{self.api}/runs/create", body)["run"]["info"]["run_id"])


def active_training_jobs(context: str) -> int:
    jobs = json.loads(kubectl(context, "-n", "ml-train", "get", "jobs", "-o", "json"))["items"]
    return sum(1 for job in jobs if job.get("status", {}).get("active"))


def seed(args: argparse.Namespace) -> None:
    plan = plan_experiments(args.experiments, args.seed, args.min_duration, args.max_duration)
    spacing = parse_duration(args.over) / max(len(plan), 1)
    print(
        f"launching {len(plan)} experiments, one every {spacing:.0f}s, "
        f"at most {args.max_parallel} training Jobs at a time",
        flush=True,
    )
    with port_forward(args.context, "mlflow", "mlflow", 5000) as mlflow_url:
        runs = MlflowRuns(mlflow_url) if args.run_ids else None
        for planned in plan:
            started = time.monotonic()
            while active_training_jobs(args.context) >= args.max_parallel:
                time.sleep(10)
            run_id = runs.create(planned) if runs else None
            job = render_job(planned, run_id, secrets.token_hex(2))
            kubectl(args.context, "create", "-f", "-", stdin=json.dumps(job))
            print(
                json.dumps(
                    {
                        "job": job["metadata"]["name"],
                        "experiment": planned.experiment,
                        "duration_s": planned.duration,
                        "run_id": run_id,
                    }
                ),
                flush=True,
            )
            if planned is not plan[-1]:
                time.sleep(max(0.0, spacing - (time.monotonic() - started)))


# ---------------------------------------------------------------------------- traffic


def traffic_rate(base_rps: float, weight: float, elapsed: float, period: float = 300.0) -> float:
    """Requests per second: a slow wave between 50% and 150% of base_rps * weight."""
    return base_rps * weight * (1 + 0.5 * math.sin(2 * math.pi * elapsed / period))


def traffic(args: argparse.Namespace) -> None:
    duration = parse_duration(args.duration)
    stats = {model: {"ok": 0, "error": 0} for model in TEAMS}
    with ExitStack() as stack:
        urls = {
            model: stack.enter_context(
                port_forward(args.context, "ml-serve", f"{model}-inference", 80)
            )
            for model in TEAMS
        }

        def drive(model: str, url: str) -> None:
            n_features = int(http_json(f"{url}/healthz")["n_features"])
            rng = random.Random(model)
            start = time.monotonic()
            while (elapsed := time.monotonic() - start) < duration:
                batch = [
                    [rng.gauss(0, 1) for _ in range(n_features)] for _ in range(rng.randint(1, 8))
                ]
                try:
                    http_json(f"{url}/predict", {"instances": batch}, timeout=5)
                    stats[model]["ok"] += 1
                except (urllib.error.URLError, TimeoutError, ConnectionError):
                    stats[model]["error"] += 1
                rate = traffic_rate(args.rps, TRAFFIC_WEIGHT[model], elapsed)
                time.sleep(rng.expovariate(rate))

        threads = [threading.Thread(target=drive, args=item, daemon=True) for item in urls.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    print(json.dumps({"duration_s": duration, "requests": stats}), flush=True)
    total = sum(s["ok"] + s["error"] for s in stats.values())
    errors = sum(s["error"] for s in stats.values())
    if total == 0 or errors > 0.01 * total:
        raise SystemExit(f"traffic failed: {errors} errors in {total} requests")


# ---------------------------------------------------------------------------- images, deploy


def images(args: argparse.Namespace) -> None:
    for name, tag in IMAGES.items():
        run(
            "docker",
            "build",
            "-t",
            tag,
            "-f",
            str(WORKLOADS / "images" / name / "Dockerfile"),
            str(WORKLOADS),
        )
    if args.load:
        run("kind", "load", "docker-image", *IMAGES.values(), "--name", args.cluster)


def images_multiarch(_args: argparse.Namespace) -> None:
    """Build both images for linux/amd64 and linux/arm64 (build check only, nothing pushed)."""
    for name in IMAGES:
        run(
            "docker",
            "buildx",
            "build",
            "--platform",
            "linux/amd64,linux/arm64",
            "-f",
            str(WORKLOADS / "images" / name / "Dockerfile"),
            str(WORKLOADS),
        )


def deploy(args: argparse.Namespace) -> None:
    kubectl(args.context, "apply", "-f", str(MLFLOW_MANIFEST))
    kubectl(args.context, "-n", "mlflow", "rollout", "status", "deploy/mlflow", "--timeout=300s")
    for name in ("inference.yaml", "experiment-cronjob.yaml", "sandbox-unlabelled-job.yaml"):
        kubectl(args.context, "apply", "-f", str(MANIFESTS / name))
    for model in TEAMS:
        kubectl(
            args.context,
            "-n",
            "ml-serve",
            "rollout",
            "status",
            f"deploy/{model}-inference",
            "--timeout=300s",
        )
    print("MLflow, inference, the scheduled experiment and the sandbox Job are deployed")


def render(args: argparse.Namespace) -> None:
    plan = plan_experiments(args.experiments, args.seed, args.min_duration, args.max_duration)
    jobs = [render_job(p, run_id=None, suffix="0000") for p in plan]
    print(yaml.safe_dump_all(jobs, sort_keys=False), end="")


# ---------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--context", default="kind-mlcost", help="kubectl context")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("images", help="build the images and load them into kind")
    p.add_argument("--cluster", default="mlcost")
    p.add_argument("--no-load", dest="load", action="store_false")
    p.set_defaults(func=images)
    sub.add_parser("images-multiarch", help="check amd64 and arm64 builds").set_defaults(
        func=images_multiarch
    )
    sub.add_parser("deploy", help="deploy MLflow and the sample workloads").set_defaults(
        func=deploy
    )
    for name, func in (("seed", seed), ("render", render)):
        p = sub.add_parser(name, help=f"{name} training experiments")
        p.add_argument("--experiments", type=int, default=12)
        p.add_argument("--seed", type=int, default=7)
        p.add_argument(
            "--min-duration", type=int, default=MIN_DURATION_S, help="seconds of training"
        )
        p.add_argument("--max-duration", type=int, default=MAX_DURATION_S)
        p.set_defaults(func=func)
        if name == "seed":
            p.add_argument("--over", default="2h", help="spread launches over this long")
            p.add_argument("--max-parallel", type=int, default=2)
            p.add_argument(
                "--no-run-ids",
                dest="run_ids",
                action="store_false",
                help="do not pre-create MLflow runs (no ml-run-id label)",
            )
    p = sub.add_parser("traffic", help="send controlled inference traffic")
    p.add_argument("--duration", default="30m")
    p.add_argument("--rps", type=float, default=2.0, help="base requests per second per model")
    p.set_defaults(func=traffic)

    args = parser.parse_args(argv)
    if getattr(args, "experiments", 1) < 1 or not 0 < getattr(args, "min_duration", 1) <= getattr(
        args, "max_duration", 1
    ):
        parser.error("need --experiments >= 1 and 0 < --min-duration <= --max-duration")
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
