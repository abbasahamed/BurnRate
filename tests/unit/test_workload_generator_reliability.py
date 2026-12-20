"""Task 1.2 review fixes: the workload generator must fail loudly, never silently.

Findings from reports/CODEX_TASK_1_2_REVIEW.md: traffic worker exceptions vanished across
threads (a model with a failed health check was reported as 0 ok / 0 errors and the run
exited 0), RPS and --max-parallel were not validated, the port-forward helper yielded without a
connection, and a rejected Job left its pre-created MLflow run RUNNING.
"""

from __future__ import annotations

import argparse
import importlib.util
import socket
import subprocess
import sys
import threading
import urllib.error
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("generate", ROOT / "workloads" / "generate.py")
assert _spec and _spec.loader
generate = importlib.util.module_from_spec(_spec)
sys.modules["generate"] = generate  # dataclasses look the module up
_spec.loader.exec_module(generate)

URLS = {model: f"http://{model}" for model in generate.TEAMS}
HEALTH = {"status": "ok", "n_features": 4}


class FakeClock:
    """Shared, thread-safe fake time: sleep() advances it instead of waiting."""

    def __init__(self) -> None:
        self.now = 0.0
        self.lock = threading.Lock()

    def monotonic(self) -> float:
        with self.lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self.lock:
            self.now += max(seconds, 0.05)


def fake_fetch(overrides: dict[str, Callable[[str], Any]]) -> Callable[..., Any]:
    """http_json stand-in: healthy services unless a URL prefix has an override."""

    def fetch(url: str, payload: dict[str, Any] | None = None, timeout: float = 10) -> Any:
        for prefix, handler in overrides.items():
            if url.startswith(prefix):
                return handler(url)
        if url.endswith("/healthz"):
            return HEALTH
        return {"predictions": [0.5]}

    return fetch


def run(overrides: dict[str, Callable[[str], Any]], duration: float = 30) -> Any:
    clock = FakeClock()
    return generate.run_traffic(
        URLS, rps=2.0, duration=duration, fetch=fake_fetch(overrides),
        clock=clock.monotonic, sleep=clock.sleep,
    )  # fmt: skip


def raises(error: BaseException) -> Callable[[str], Any]:
    def handler(url: str) -> Any:
        raise error

    return handler


def only_health(handler: Callable[[str], Any]) -> Callable[[str], Any]:
    def wrapped(url: str) -> Any:
        return handler(url) if url.endswith("/healthz") else {"predictions": [0.5]}

    return wrapped


# ---------------------------------------------------------------------------- traffic


def test_healthy_run_has_requests_for_every_model_and_no_problems() -> None:
    results = run({})
    assert set(results) == set(generate.TEAMS)
    assert all(r.ok > 0 and r.error == 0 and r.failure is None for r in results.values())
    assert generate.traffic_problems(results) == []


def test_health_check_timeout_is_propagated_not_hidden() -> None:
    # The review's fault injection: fraud-detector's /healthz times out.
    results = run({"http://fraud-detector": only_health(raises(TimeoutError("timed out")))})
    assert results["fraud-detector"].failure is not None
    assert "timed out" in results["fraud-detector"].failure
    problems = generate.traffic_problems(results)
    assert any("fraud-detector" in p and "health" in p for p in problems)
    assert results["churn-predictor"].ok > 0 and results["reco-ranker"].ok > 0


@pytest.mark.parametrize(
    "body", [{"status": "ok"}, {"n_features": "four"}, {"n_features": 0}, ["not", "a", "dict"]]
)
def test_malformed_health_response_fails_the_model(body: Any) -> None:
    results = run({"http://reco-ranker": only_health(lambda url: body)})
    assert results["reco-ranker"].failure is not None
    assert "n_features" in results["reco-ranker"].failure
    assert any("reco-ranker" in p for p in generate.traffic_problems(results))


def test_unexpected_worker_exception_is_propagated() -> None:
    def explode(url: str) -> Any:
        if url.endswith("/healthz"):
            return HEALTH
        raise RuntimeError("worker bug")

    results = run({"http://churn-predictor": explode})
    assert "RuntimeError: worker bug" in (results["churn-predictor"].failure or "")
    assert any("churn-predictor" in p for p in generate.traffic_problems(results))


def test_a_model_with_zero_requests_is_never_a_success() -> None:
    results = {
        "churn-predictor": generate.ModelTraffic(ok=10),
        "fraud-detector": generate.ModelTraffic(),
        "reco-ranker": generate.ModelTraffic(ok=10),
    }
    assert any(
        "fraud-detector" in p and "no requests" in p for p in generate.traffic_problems(results)
    )


def test_request_errors_are_counted_exactly_and_judged_per_model() -> None:
    calls = {"n": 0}

    def every_fourth_fails(url: str) -> Any:
        if url.endswith("/healthz"):
            return HEALTH
        calls["n"] += 1
        if calls["n"] % 4 == 0:
            raise urllib.error.URLError("connection reset")
        return {"predictions": [0.5]}

    results = run({"http://fraud-detector": every_fourth_fails})
    fraud = results["fraud-detector"]
    assert fraud.ok + fraud.error == calls["n"]
    assert fraud.error == calls["n"] // 4 and fraud.failure is None
    problems = generate.traffic_problems(results)
    # 25 % errors on one model fails the run even though the cluster-wide rate is lower.
    assert any("fraud-detector" in p and "error" in p for p in problems)


def test_malformed_predict_response_counts_as_an_error() -> None:
    def bad_json(url: str) -> Any:
        if url.endswith("/healthz"):
            return HEALTH
        raise ValueError("Expecting value: line 1 column 1")

    results = run({"http://reco-ranker": bad_json})
    assert results["reco-ranker"].ok == 0 and results["reco-ranker"].error > 0


@pytest.mark.parametrize("text", ["0", "-1", "nan", "inf", "-inf", "abc", ""])
def test_invalid_rps_is_rejected(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        generate.positive_rps(text)
    with pytest.raises(SystemExit) as exc:
        generate.main(["traffic", "--rps", text, "--duration", "1s"])
    assert exc.value.code == 2


def test_valid_rps_is_accepted() -> None:
    assert generate.positive_rps("0.5") == 0.5


def test_run_traffic_rejects_invalid_rps_directly() -> None:
    with pytest.raises(ValueError, match="rps"):
        generate.run_traffic(URLS, rps=float("nan"), duration=1)


def _patch_services(monkeypatch: pytest.MonkeyPatch, fetch: Callable[..., Any]) -> None:
    @contextmanager
    def fake_forward(context: str, namespace: str, service: str, port: int) -> Iterator[str]:
        yield f"http://{service.removesuffix('-inference')}"

    clock = FakeClock()
    monkeypatch.setattr(generate, "port_forward", fake_forward)
    monkeypatch.setattr(generate, "http_json", fetch)
    monkeypatch.setattr(generate.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(generate.time, "sleep", clock.sleep)


def test_traffic_command_exits_nonzero_when_one_model_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_services(
        monkeypatch, fake_fetch({"http://fraud-detector": only_health(raises(TimeoutError("t")))})
    )
    with pytest.raises(SystemExit) as exc:
        generate.main(["traffic", "--duration", "20s"])
    assert exc.value.code not in (0, None)
    assert "fraud-detector" in str(exc.value.code)
    assert '"fraud-detector"' in capsys.readouterr().out  # the counts are still printed


def test_traffic_command_succeeds_when_every_model_is_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_services(monkeypatch, fake_fetch({}))
    generate.main(["traffic", "--duration", "20s"])


# ---------------------------------------------------------------------------- seed


@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_invalid_max_parallel_is_rejected(value: str) -> None:
    with pytest.raises(SystemExit) as exc:
        generate.main(["seed", "--max-parallel", value])
    assert exc.value.code == 2


def test_unfinished_jobs_include_just_created_ones() -> None:
    jobs = [
        {"status": {}},  # just accepted: no status.active yet
        {"status": {"active": 1}},
        {"status": {"succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}},
        {"status": {"failed": 2, "conditions": [{"type": "Failed", "status": "True"}]}},
        {"status": {"conditions": [{"type": "Suspended", "status": "True"}]}},
    ]
    assert generate.count_unfinished(jobs) == 3


class FakeProcess:
    def __init__(self, exited: bool = False) -> None:
        self.exited = exited

    def poll(self) -> int | None:
        return 1 if self.exited else None


def test_port_forward_readiness_times_out_instead_of_yielding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(generate.time, "sleep", lambda s: None)
    closed = generate.free_port()  # nothing listens there: every connect is refused
    with pytest.raises(SystemExit, match="not ready"):
        generate.wait_for_port(closed, FakeProcess(), "mlflow", attempts=3)


def test_port_forward_readiness_reports_an_exited_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(generate.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit, match="failed"):
        generate.wait_for_port(1, FakeProcess(exited=True), "mlflow", attempts=3)


def test_port_forward_readiness_returns_once_listening() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        generate.wait_for_port(sock.getsockname()[1], FakeProcess(), "mlflow", attempts=3)


class FakeRuns:
    def __init__(self) -> None:
        self.failed: list[str] = []

    def fail(self, run_id: str) -> None:
        self.failed.append(run_id)


def completed(code: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout="", stderr=stderr)


JOB = {"metadata": {"name": "train-x-000-ab12", "namespace": "ml-train"}}


def test_rejected_job_marks_its_mlflow_run_failed() -> None:
    runs = FakeRuns()
    answers = iter([completed(1, "admission webhook denied the request"), completed(1, "NotFound")])
    with pytest.raises(SystemExit, match="rejected"):
        generate.submit_job(
            "kind-mlcost", JOB, "run-1", runs, run_kubectl=lambda *a, **k: next(answers)
        )
    assert runs.failed == ["run-1"]


def test_ambiguous_create_that_actually_landed_keeps_the_run() -> None:
    runs = FakeRuns()
    answers = iter([completed(1, "i/o timeout"), completed(0)])
    generate.submit_job(
        "kind-mlcost", JOB, "run-1", runs, run_kubectl=lambda *a, **k: next(answers)
    )
    assert runs.failed == []


def test_unknown_outcome_leaves_the_run_untouched() -> None:
    runs = FakeRuns()
    answers = iter([completed(1, "i/o timeout"), completed(1, "Unable to connect to the server")])
    with pytest.raises(SystemExit, match="unknown"):
        generate.submit_job(
            "kind-mlcost", JOB, "run-1", runs, run_kubectl=lambda *a, **k: next(answers)
        )
    assert runs.failed == []


def test_accepted_job_needs_no_cleanup() -> None:
    runs = FakeRuns()
    generate.submit_job("kind-mlcost", JOB, None, None, run_kubectl=lambda *a, **k: completed(0))
    assert runs.failed == []


def test_mlflow_fail_ends_the_run_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        generate, "http_json", lambda url, payload=None, timeout=10: sent.append((url, payload))
    )
    generate.MlflowRuns("http://mlflow").fail("run-1")
    url, payload = sent[0]
    assert url.endswith("/api/2.0/mlflow/runs/update")
    assert (
        payload["run_id"] == "run-1" and payload["status"] == "FAILED" and payload["end_time"] > 0
    )
