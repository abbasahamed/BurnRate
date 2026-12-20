# Changelog

All notable changes to BurnRate are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

Every change to `contracts/` or `src/mlcost/models.py` needs an entry under **Contract**.

## [Unreleased]

### Added

- Repository scaffold, Python project (`mlcost` package and CLI), and multi-agent working rules
  (`AGENTS.md`, `CLAUDE.md`, `docs/build-log.md`). Task 0.1.
- Kyverno label policies (task 1.3): `deploy/policies/kyverno/require-ml-labels.yaml` enforces
  the `contracts/labels.md` labels in `ml-train` and `ml-serve` on Pods, Jobs, CronJobs,
  Deployments and StatefulSets; `audit-sandbox-label-style.yaml` audits cloud-style label
  mistakes in `ml-sandbox`; Kyverno CLI tests, `make/kyverno.mk` (`policy-test`) and
  `docs/labels.md`.
- Sample ML workloads and MLflow (task 1.2, Claude Code): multi-arch scikit-learn trainer and
  FastAPI inference images, a training Job template, an experiment CronJob, inference
  Deployments, Services and a ServiceMonitor for three models across two teams, a deliberately
  unlabelled sandbox Job, MLflow in `deploy/platform/mlflow.yaml`, `workloads/generate.py` and
  `make/workloads.mk` (`images`, `seed`, `traffic`).

- OpenCost collector (task 2.1, Claude Code): `collectors/opencost.py` (UTC-day `/allocation`
  client with bounded retries, Decimal parsing, canonical label keys, node-aware idle rows,
  provisional partial days, replace-per-day writes), shared `collectors/base.py` (watermarks,
  `CollectorError`, `utc_days`) and `db.upsert_rows`; real OpenCost fixtures under
  `tests/fixtures/opencost/`.

### Fixed

- Kyverno label policies (task 1.3 maintenance): a workload whose Pod template has no
  `metadata` block no longer makes every policy return `no such key: metadata` in the Kyverno
  CLI; it is denied for its missing labels in `ml-train` / `ml-serve` and admitted in
  `ml-sandbox`. `check_failures.py` now compares failures by namespace and count, rejects
  ambiguous fixture names, and fails on evaluation errors or an incomplete run.

### Contract

- Initial contract v1 (task 0.1): `contracts/labels.md`, `contracts/schema.sql` (10 tables,
  6 views), `contracts/openapi.yaml`, `contracts/metrics.md`, `contracts/focus_columns.md` and
  `src/mlcost/models.py`. Differences from BUILD_PLAN section 8, and the reasons for them, are
  listed in `docs/contract-decisions.md`.
- Review corrections (task 0.1A, `docs/contract-decisions.md` R1 to R18): money and quantity
  types reject floats and enforce column precision; `to_money` checks overflow after rounding;
  `k8s_allocations` key includes `node`; billing periods must have positive length; zero
  denominator and signed residual rules for reconciliation; `mlcost_round_half_even` SQL
  function; conservation tolerance capped at 0.01; display amounts are exactly 2 places;
  `AllocationResult` and the `check_conservation` `cfg` parameter; model-aware experiment join;
  stricter budget checks; secrets refused in YAML.
- Re-review residuals (task 0.1C, R18b, R6b, R8b): allowlisted `mlcost migrate` error
  messages; exact `mlcost_div_round_half_even` SQL function used by
  `v_cost_per_1k_requests`; `UnallocatedOffender.source` limited to allocation sources;
  `ModelDetail.requests >= 0`; display amounts up to 24 integer digits, computed exactly.
