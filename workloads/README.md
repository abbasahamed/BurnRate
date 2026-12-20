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
| `images/trainer/` | Python 3.12 + scikit-learn trainer. `--duration` sets the wall-clock training time (it keeps refitting, so a CPU stays busy); it logs params, `val_auc` and tags to MLflow |
| `images/inference/` | FastAPI server with `/predict`, `/healthz` and `/metrics` (`inference_requests_total{model}`) |
| `manifests/` | Training Job template, experiment CronJob, inference Deployments, Services and ServiceMonitor, the sandbox Job |
| `generate.py` | Builds images, loads them into kind, deploys, launches experiments, sends traffic |
| `tests/` | Trainer and inference tests (run with `make workloads-test`) |

MLflow itself is in `deploy/platform/mlflow.yaml`: a SQLite backend and artifacts on one PVC,
served at `http://mlflow.mlflow.svc:5000`.

## Run it

```bash
make images            # build both images, kind load into mlcost
make seed              # deploy, then 12 experiments over 2 hours
make traffic           # 30 minutes of varying inference traffic
```

Each target can be tuned, for example `EXPERIMENTS=6 OVER=30m MAX_PARALLEL=1`, or
`TRAFFIC_DURATION=10m TRAFFIC_RPS=1`. `uv run python workloads/generate.py --help` lists every
option. `make images-multiarch` checks the linux/amd64 and linux/arm64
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
- **Durations:** experiments train for 6 to 15 minutes and the CronJob for 7. OpenCost here
  queries Prometheus at a 5-minute resolution, so it counts a Pod's cost in whole 5-minute
  samples. A short Pod can be missed entirely or rounded up to a full sample, depending on how
  its lifetime lines up with the sample points. In the first live run, Pods of 43 to 114
  seconds were missing, and a 133-second Pod was charged a full 5 minutes. Longer runs span
  several samples and are reliably visible, but their costs are still approximate.
- **Security:** all pods run as non-root (UID 10001; MLflow as 1000) with all capabilities
  dropped, privilege escalation disabled and seccomp `RuntimeDefault`. The trainer, inference
  and sandbox containers also have a read-only root filesystem. MLflow and its init container
  do not: they write only to the PVC and an emptyDir `/tmp`, but the upstream image has not
  been verified with a read-only root.
- **Traffic** is sent from your machine through `kubectl port-forward`, so the load generator
  adds no pod cost of its own to any model.
- **Failures are loud:** `traffic` exits nonzero if any model fails its health check, sends no
  requests, or exceeds 1% request errors; the printed counts include each model's failure.
  `seed` validates `--max-parallel`, counts just-created Jobs against it, and ends a
  pre-created MLflow run as FAILED when Kubernetes definitely rejects its Job.

## Known limitations (non-blocking hardening)

- Pods mount the default service-account token; none of these containers needs the Kubernetes
  API, so `automountServiceAccountToken: false` could be set.
- MLflow is pinned by version tag (`v3.18.2`), not by digest, and runs without a read-only root
  filesystem.
- `inference_requests_total` counts every `/predict` request, including rejected ones, not
  successful predictions.
- Per-Pod costs are approximate at OpenCost's 5-minute resolution (see Durations); a shorter
  resolution should be tested before it is adopted.
