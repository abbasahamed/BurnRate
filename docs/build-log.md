# Build log

BurnRate is built by three AI coding tools working in parallel lanes, with a human
maintainer reviewing and merging. This log is the record of who built what, and the proof of
the planned 40 / 30 / 30 effort split (Claude Code / Antigravity / Codex, 100 points in total).

**Rule:** every merged PR adds one row. Use the real PR number once GitHub assigns it; until a
PR exists, write `pending` and fill the number in when it is opened. Never guess a number.

| PR | tool | task ID | points |
| --- | --- | --- | --- |
| [PR #1](https://github.com/abbasahamed/BurnRate/pull/1) | Claude Code | 0.1 | 4 |
| [PR #2](https://github.com/abbasahamed/BurnRate/pull/2) | Claude Code | 1.3 | 2 |
| [PR #3](https://github.com/abbasahamed/BurnRate/pull/3) | Codex | 1.1 | 5 |
| [PR #6](https://github.com/abbasahamed/BurnRate/pull/6) | Claude Code | 1.3 (maintenance) | 0 |
| [PR #5](https://github.com/abbasahamed/BurnRate/pull/5) | Claude Code | 1.2 | 5 |
| [PR #8](https://github.com/abbasahamed/BurnRate/pull/8) | Claude Code | 2.1 | 5 |
| [PR #9](https://github.com/abbasahamed/BurnRate/pull/9) | Codex | 1.1 (monitoring maintenance) | 0 |
| [PR #10](https://github.com/abbasahamed/BurnRate/pull/10) | Codex | 2.3 | 3 |

## Running totals (merged PRs only; shown as they will read once PR #8 merges)

| Tool | Planned | Merged |
| --- | --- | --- |
| Claude Code | 40 | 16 |
| Antigravity | 30 | 0 |
| Codex | 30 | 8 |
| **Total** | 100 | 24 |

## Notes

### Task 0.1: scaffold and shared contracts (Claude Code, 4 points)

Foundation branch `cc/scaffold`, PR #1.

- Repository layout from the build plan; future modules are typed stubs that raise
  `NotImplementedError` and name their task.
- Contract v1: `contracts/labels.md`, `schema.sql` (10 tables, 6 views), `openapi.yaml`,
  `metrics.md`, `focus_columns.md`, and `src/mlcost/models.py`. Nineteen plan
  inconsistencies were resolved and eight ambiguities flagged; see `docs/contract-decisions.md`.
- Python project with uv (Python 3.12, `uv.lock`), Ruff, strict mypy and pytest; `mlcost` CLI
  with `version` and `migrate`; idempotent, advisory-locked migration runner in `db.py`.
- `AGENTS.md`, `CLAUDE.md` and this log.
- Tests: unit (money precision, models, config, CLI), contract consistency across all
  contract files, and integration tests on PostgreSQL 17 (migration idempotency, concurrency,
  constraints, all six views against a hand-computed dataset).

### Task 1.3: Kyverno label enforcement (Claude Code, 2 points)

Branch `cc/kyverno`, PR #2. Running totals count it once it is merged.

- `deploy/policies/kyverno/require-ml-labels.yaml`: five CEL ValidatingPolicies (Deny) for the
  `contracts/labels.md` labels in `ml-train` and `ml-serve`, with autogen for Deployments,
  StatefulSets, Jobs and CronJobs.
- `deploy/policies/kyverno/audit-sandbox-label-style.yaml`: Audit-only checks for cloud-style
  keys and invalid values in `ml-sandbox`.
- Kyverno CLI tests, `check_failures.py`, `make/kyverno.mk` (`policy-test`) and
  `docs/labels.md`.

### Task 1.3 maintenance: template metadata fix (Claude Code, 0 points)

Branch `cc/kyverno-metadata-fix`, PR #6. No extra effort points.

- The label policies no longer error in the Kyverno CLI on Pod templates without `metadata`;
  they read labels with `has()` so autogen still checks the template, not the controller.
- `check_failures.py` compares failures by namespace and count, rejects ambiguous fixtures and
  fails on evaluation errors or an incomplete run (both findings from the PR #2 review).

### Task 1.2: sample ML workloads (Claude Code, 5 points)

Branch `cc/workloads`, PR #5. The plan assigned this task to Antigravity; it was reassigned to
Claude Code, which built it. The earlier `agy/workloads` branch had no commits and is left
as it was.

- Trainer and inference images (Python 3.12, scikit-learn, FastAPI), multi-arch and non-root.
- Manifests for three models across two teams: training Job template, experiment CronJob,
  inference Deployments, Services and a ServiceMonitor, plus one unlabelled `ml-sandbox` Job.
- MLflow in `deploy/platform/mlflow.yaml`; `workloads/generate.py` and `make/workloads.mk`.
- Verified live on `kind-mlcost`: MLflow runs with contract tags, Prometheus request counts,
  OpenCost cost by `ml-model` and `__unallocated__`, and the task 1.3 policies in Audit.
