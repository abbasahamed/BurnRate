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
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = ROOT / "workloads"
MANIFESTS = WORKLOADS / "manifests"
MLFLOW_MANIFEST = ROOT / "deploy" / "platform" / "mlflow.yaml"
# OpenCost on kind-mlcost queries Prometheus at a 300 s resolution
# (PROMETHEUS_QUERY_RESOLUTION_SECONDS). A Pod's cost is then counted in whole 5-minute
# samples: a short Pod may be missed or rounded up to a full sample, depending on how it lines
# up with the sample points. Experiments run 6 to 15 minutes so each spans several samples;
# that improves visibility but does not make per-Pod costs exact.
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
        wait_for_port(local, process, service)
        yield f"http://127.0.0.1:{local}"
    finally:
        process.terminate()
        process.wait(timeout=10)


class _Process(Protocol):
    """The part of subprocess.Popen that wait_for_port needs."""

    def poll(self) -> int | None: ...


def wait_for_port(port: int, process: _Process, service: str, attempts: int = 50) -> None:
    """Return once 127.0.0.1:port accepts connections; raise if it never does."""
    for _ in range(attempts):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        if process.poll() is not None:
            raise SystemExit(f"port-forward to {service} failed")
        time.sleep(0.2)
    raise SystemExit(f"port-forward to {service} not ready after {attempts * 0.2:.0f}s")


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"{text!r} must be at least 1")
    return value


def positive_rps(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"rps must be positive and finite, not {text!r}")
    return value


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

    def fail(self, run_id: str) -> None:
        """End a run whose Job never started, so it does not stay RUNNING forever."""
        body = {"run_id": run_id, "status": "FAILED", "end_time": int(time.time() * 1000)}
        http_json(f"{self.api}/runs/update", body)


def count_unfinished(jobs: list[dict[str, Any]]) -> int:
    """Jobs without a terminal condition: running, pending, or accepted moments ago.

    status.active is filled in asynchronously, so a Job created a second ago is not active yet;
    counting it anyway keeps --max-parallel a real cap.
    """
    terminal = {"Complete", "Failed"}
    return sum(
        1
        for job in jobs
        if not any(
            c.get("type") in terminal and c.get("status") == "True"
            for c in job.get("status", {}).get("conditions", [])
        )
        and not job.get("spec", {}).get("suspend")
    )


def active_training_jobs(context: str) -> int:
    jobs = json.loads(kubectl(context, "-n", "ml-train", "get", "jobs", "-o", "json"))["items"]
    return count_unfinished(jobs)


def _kubectl_result(
    context: str, *args: str, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        kubectl_cmd(context, *args), input=stdin, capture_output=True, text=True, check=False
    )


class _Runs(Protocol):
    def fail(self, run_id: str) -> None: ...


def submit_job(
    context: str,
    job: dict[str, Any],
    run_id: str | None,
    runs: _Runs | None,
    run_kubectl: Callable[..., subprocess.CompletedProcess[str]] = _kubectl_result,
) -> None:
    """Create the Job. If creation fails, settle the pre-created MLflow run's fate.

    A failed `kubectl create` is ambiguous (the request may have landed before a timeout), so
    the Job is looked up by name first: present means it was accepted; absent means a definite
    rejection, and the run is ended as FAILED; if the lookup fails too, nothing is changed.
    """
    created = run_kubectl(context, "create", "-f", "-", stdin=json.dumps(job))
    if created.returncode == 0:
        return
    meta = job["metadata"]
    found = run_kubectl(context, "-n", meta["namespace"], "get", "job", meta["name"], "-o", "name")
    if found.returncode == 0:
        print(f"kubectl create reported an error, but Job {meta['name']} exists", flush=True)
        return
    reason = created.stderr.strip()
    if "notfound" not in found.stderr.lower().replace(" ", ""):
        raise SystemExit(
            f"Job {meta['name']}: outcome unknown, MLflow run {run_id} left as is: {reason}; "
            f"lookup: {found.stderr.strip()}"
        )
    if run_id and runs:
        runs.fail(run_id)
    raise SystemExit(f"Job {meta['name']} rejected (MLflow run {run_id} marked FAILED): {reason}")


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
            submit_job(args.context, job, run_id, runs)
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


@dataclass
class ModelTraffic:
    """One model's traffic outcome. failure is set when the worker could not run at all."""

    ok: int = 0
    error: int = 0
    failure: str | None = None


# Per-request errors that count against the error budget; anything else ends the worker.
REQUEST_ERRORS = (urllib.error.URLError, OSError, ValueError)


def _health_features(health: Any) -> int:
    value = health.get("n_features") if isinstance(health, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"malformed health response, need a positive n_features: {health!r}")
    return value


def drive_model(
    model: str,
    url: str,
    rps: float,
    duration: float,
    result: ModelTraffic,
    fetch: Callable[..., Any],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    """Send traffic to one model for `duration` seconds, counting into `result`."""
    try:
        n_features = _health_features(fetch(f"{url}/healthz"))
    except Exception as error:  # the run fails; the reason is kept for the summary
        result.failure = f"health check failed: {type(error).__name__}: {error}"
        return
    rng = random.Random(model)
    start = clock()
    try:
        while (elapsed := clock() - start) < duration:
            batch = [[rng.gauss(0, 1) for _ in range(n_features)] for _ in range(rng.randint(1, 8))]
            try:
                fetch(f"{url}/predict", {"instances": batch}, timeout=5)
                result.ok += 1
            except REQUEST_ERRORS:
                result.error += 1
            sleep(rng.expovariate(traffic_rate(rps, TRAFFIC_WEIGHT[model], elapsed)))
    except Exception as error:  # an unexpected bug must not vanish with its thread
        result.failure = f"worker stopped: {type(error).__name__}: {error}"


def run_traffic(
    urls: dict[str, str],
    rps: float,
    duration: float,
    fetch: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, ModelTraffic]:
    """Drive every model in its own thread; every worker's outcome comes back to the caller."""
    if not math.isfinite(rps) or rps <= 0:
        raise ValueError(f"rps must be positive and finite, not {rps!r}")
    results = {model: ModelTraffic() for model in urls}
    threads = [
        threading.Thread(
            target=drive_model,
            args=(model, url, rps, duration, results[model]),
            kwargs={
                "fetch": fetch or http_json,
                "clock": clock or time.monotonic,
                "sleep": sleep or time.sleep,
            },
            name=f"traffic-{model}",
        )
        for model, url in urls.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def traffic_problems(results: dict[str, ModelTraffic], max_error_rate: float = 0.01) -> list[str]:
    """Every reason the run failed. A model counts only if it really served requests."""
    problems = []
    for model, result in results.items():
        total = result.ok + result.error
        if result.failure:
            problems.append(f"{model}: {result.failure}")
        elif total == 0:
            problems.append(f"{model}: no requests were sent")
        elif result.ok == 0 or result.error > max_error_rate * total:
            problems.append(f"{model}: {result.error} errors in {total} requests")
    return problems


def traffic(args: argparse.Namespace) -> None:
    duration = parse_duration(args.duration)
    with ExitStack() as stack:
        urls = {
            model: stack.enter_context(
                port_forward(args.context, "ml-serve", f"{model}-inference", 80)
            )
            for model in TEAMS
        }
        results = run_traffic(urls, args.rps, duration)
    stats = {
        model: {"ok": r.ok, "error": r.error, **({"failure": r.failure} if r.failure else {})}
        for model, r in results.items()
    }
    print(json.dumps({"duration_s": duration, "requests": stats}), flush=True)
    problems = traffic_problems(results)
    if problems:
        raise SystemExit("traffic failed: " + "; ".join(problems))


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
            p.add_argument("--max-parallel", type=positive_int, default=2)
            p.add_argument(
                "--no-run-ids",
                dest="run_ids",
                action="store_false",
                help="do not pre-create MLflow runs (no ml-run-id label)",
            )
    p = sub.add_parser("traffic", help="send controlled inference traffic")
    p.add_argument("--duration", default="30m")
    p.add_argument(
        "--rps", type=positive_rps, default=2.0, help="base requests per second per model"
    )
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
