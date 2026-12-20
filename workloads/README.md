# Sample ML workloads (task 1.2)

Realistic, labelled ML workloads that give BurnRate something to measure on the local kind
cluster (`kind-mlcost`).

| Model | Team | Training | Serving |
| --- | --- | --- | --- |
| `churn-predictor` | `growth` | Jobs, 1 CPU | gbm, 250m on the serve pool |
| `fraud-detector` | `risk` | Jobs, 1.5 CPU, plus a CronJob every 20 min | rf, 250m on the serve pool |
| `reco-ranker` | `growth` | Jobs, 1 CPU | logreg, 250m on the serve pool |
| none | none | `adhoc-feature-backfill` in `ml-sandbox`, **deliberately unlabelled** | none |

Every pod template carries the labels from `contracts/labels.md`, and they pass the Kyverno
policies in `deploy/policies/kyverno/`. Training runs are logged to MLflow with the same tags
(`ml-model`, `ml-team`, `ml-experiment`, `ml-stage`). The MLflow experiment name equals the
`ml-experiment` label, which is the join BurnRate uses.

## Layout

| Path | What |
| --- | --- |
| `mlwork/` | Shared model code: deterministic synthetic datasets per model, and the estimators (logreg, rf, gbm) |
| `images/trainer/` | Python 3.12 + scikit-learn trainer. `--duration` controls CPU time; it logs params, `val_auc` and tags to MLflow |
| `images/inference/` | FastAPI server with `/predict`, `/healthz` and `/metrics` (`inference_requests_total{model}`) |
| `manifests/` | Training Job template, experiment CronJob, inference Deployments, Services and ServiceMonitor, the sandbox Job |
| `generate.py` | Builds images, loads them into kind, deploys, launches experiments, sends traffic |
| `tests/` | Trainer and inference tests (run with `make -f make/workloads.mk workloads-test`) |

MLflow itself is in `deploy/platform/mlflow.yaml`: a SQLite backend and artifacts on one PVC,
served at `http://mlflow.mlflow.svc:5000`.

## Run it

```bash
make -f make/workloads.mk images            # build both images, kind load into mlcost
make -f make/workloads.mk seed              # deploy, then 12 experiments over 2 hours
make -f make/workloads.mk traffic           # 30 minutes of varying inference traffic
```

Each target can be tuned, for example `EXPERIMENTS=6 OVER=30m MAX_PARALLEL=1`, or
`TRAFFIC_DURATION=10m TRAFFIC_RPS=1`. `uv run python workloads/generate.py --help` lists every
option. `make -f make/workloads.mk images-multiarch` checks the linux/amd64 and linux/arm64
builds.

## Design notes

- **Safe model loading:** the inference server retrains its model at start-up from the
  deterministic dataset (a few seconds), so no pickle is ever loaded. The trainer logs a JSON
  model summary as its artifact, never a pickled model.
- **`ml-run-id`:** `generate.py seed` pre-creates each MLflow run over the REST API and passes
  its ID to the pod, both as the `ml-run-id` label and as `MLFLOW_RUN_ID`. The trainer then
  resumes that run. The CronJob cannot know a run ID in advance, so its pods carry no
  `ml-run-id`.
- **Resources:** the shared laptop cluster has about 4 usable CPUs, so `seed` runs at most
  `MAX_PARALLEL` training Jobs at once. The CronJob uses `concurrencyPolicy: Forbid`.
- **Durations:** experiments train for 6 to 15 minutes and the CronJob for 7. OpenCost samples
  Prometheus every 5 minutes here, so it never costs a pod that lives less than one sample.
  In the first live run, every Job under about 130 seconds was missing from OpenCost.
- **Security:** all pods run as non-root (UID 10001; MLflow as 1000) with a read-only root
  filesystem, all capabilities dropped and seccomp `RuntimeDefault`.
- **Traffic** is sent from your machine through `kubectl port-forward`, so the load generator
  adds no pod cost of its own to any model.
