import app as inference
import pytest
from fastapi.testclient import TestClient
from mlwork import MODELS


@pytest.fixture
def client() -> TestClient:
    with TestClient(inference.create_app("fraud-detector", "logreg")) as test_client:
        yield test_client


def _counter(text: str, model: str) -> float:
    for line in text.splitlines():
        if line.startswith(f'inference_requests_total{{model="{model}"}}'):
            return float(line.split()[-1])
    raise AssertionError("counter not found")


def test_predict_returns_probabilities(client: TestClient) -> None:
    n = MODELS["fraud-detector"].n_features
    response = client.post("/predict", json={"instances": [[0.0] * n, [1.0] * n]})
    assert response.status_code == 200
    body = response.json()
    assert body["model"] == "fraud-detector"
    assert len(body["predictions"]) == 2
    assert all(0.0 <= p <= 1.0 for p in body["predictions"])


@pytest.mark.parametrize(
    "payload",
    [{"instances": [[0.0, 1.0]]}, {"instances": []}, {"rows": [[0.0]]}, {"instances": [["x"]]}],
)
def test_bad_input_is_rejected(client: TestClient, payload: object) -> None:
    assert client.post("/predict", json=payload).status_code == 422


def test_batch_size_is_limited(client: TestClient) -> None:
    n = MODELS["fraud-detector"].n_features
    response = client.post("/predict", json={"instances": [[0.0] * n] * 101})
    assert response.status_code == 422


def test_metrics_count_requests_by_model(client: TestClient) -> None:
    n = MODELS["fraud-detector"].n_features
    before = _counter(client.get("/metrics").text, "fraud-detector")
    for _ in range(3):
        client.post("/predict", json={"instances": [[0.5] * n]})
    client.post("/predict", json={"instances": [[0.5]]})  # rejected requests count too
    after = _counter(client.get("/metrics").text, "fraud-detector")
    assert after - before == 4


def test_health_reports_model(client: TestClient) -> None:
    body = client.get("/healthz").json()
    assert body["status"] == "ok" and body["model"] == "fraud-detector"
    assert body["n_features"] == MODELS["fraud-detector"].n_features
    assert 0.5 < body["val_auc"] <= 1.0


def test_unknown_model_refuses_to_start() -> None:
    with pytest.raises(ValueError, match="unknown model"):
        inference.create_app("Churn", "rf")
