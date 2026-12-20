"""BurnRate sample inference server (task 1.2).

Safe model loading: the model is rebuilt at start-up from the deterministic dataset in
``mlwork`` (a few seconds of training), so no pickle or other code-executing format is ever
deserialised. ``/metrics`` exposes ``inference_requests_total{model="..."}``, the counter the
BurnRate ``prom_usage`` collector reads.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Request, Response
from mlwork import ALGOS, MODELS, build_estimator, make_dataset, validation_auc
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, generate_latest
from pydantic import BaseModel, Field

MAX_BATCH = 100


class PredictRequest(BaseModel):
    instances: Annotated[list[list[float]], Field(min_length=1, max_length=MAX_BATCH)]


class PredictResponse(BaseModel):
    model: str
    predictions: list[float]


def create_app(model: str, algo: str) -> FastAPI:
    if model not in MODELS:
        raise ValueError(f"unknown model {model!r}: use one of {', '.join(sorted(MODELS))}")
    if algo not in ALGOS:
        raise ValueError(f"unknown algorithm {algo!r}")
    n_features = MODELS[model].n_features
    registry = CollectorRegistry()
    requests_total = Counter(
        "inference_requests", "Prediction requests received.", ["model"], registry=registry
    )
    requests_total.labels(model=model)  # export 0 before the first request
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        x_train, x_val, y_train, y_val = make_dataset(model)
        estimator = build_estimator(algo, seed=0).fit(x_train, y_train)
        state.update(estimator=estimator, val_auc=round(validation_auc(estimator, x_val, y_val), 6))
        yield

    app = FastAPI(title=f"BurnRate sample inference: {model}", lifespan=lifespan)

    @app.middleware("http")
    async def count_predictions(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path == "/predict":
            requests_total.labels(model=model).inc()
        return await call_next(request)

    @app.post("/predict", response_model=PredictResponse)
    def predict(body: PredictRequest) -> PredictResponse:
        if any(len(row) != n_features for row in body.instances):
            raise HTTPException(422, f"each instance needs exactly {n_features} features")
        probabilities = state["estimator"].predict_proba(body.instances)[:, 1]
        return PredictResponse(model=model, predictions=[round(float(p), 6) for p in probabilities])

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "model": model,
            "algo": algo,
            "n_features": n_features,
            "val_auc": state["val_auc"],
        }

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app


def app_from_env() -> FastAPI:
    return create_app(os.environ["MODEL_NAME"], os.environ.get("MODEL_ALGO", "gbm"))
