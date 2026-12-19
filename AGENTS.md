# AGENTS.md: rules for everyone working on BurnRate

Read this file first, every session, whether you are Claude Code, Codex, Antigravity or a
human. It is the single source of working rules. Tool-specific files (`CLAUDE.md`) only add
to it.

## 1. What BurnRate is

BurnRate is an open-source FinOps platform for machine learning. It answers: **"How much did
this model cost us, and which experiment burned the money?"**

```
OpenCost /allocation ─┐
FOCUS billing exports ├─► collectors ─► PostgreSQL raw tables ─► reconcile ─► allocate ─► allocated_costs
MLflow runs ──────────┤                                                                      │
Prometheus usage ─────┘                    REST API · /metrics · CLI · Grafana · budgets ◄────┘
```

- **Collectors** read each source and write raw tables idempotently.
- The **reconciler** scales OpenCost's list-price pod costs to what the cloud actually billed
  for each node.
- The **allocation engine** assigns every dollar to a model, experiment, team and stage, or
  to `__shared__` / `__unallocated__` (with a reason). It never drops a dollar.
- The **API, exporter, CLI and dashboards** read `allocated_costs` and the SQL views.

Names: the project and Helm chart are **BurnRate** (`deploy/helm/burnrate/`, image
`ghcr.io/abbasahamed/burnrate`, repo `abbasahamed/BurnRate`). The Python package, the CLI and
the local kind cluster are **`mlcost`**. The license is Apache-2.0.

## 2. Repository map

| Path | What | Owner (task) |
| --- | --- | --- |
| `contracts/` | **The contract**: labels, schema, OpenAPI, metrics, FOCUS columns | Claude Code (0.1, `contract:` PRs) |
| `src/mlcost/models.py` | **The contract** in Python: Pydantic models, enums, constants | Claude Code (0.1, `contract:` PRs) |
| `src/mlcost/config.py` | `mlcost.yaml` / `budgets.yaml` schema and loader | Claude Code (0.1, 3.4) |
| `src/mlcost/db.py` | Connections (UTC-pinned), idempotent migration runner, upsert helpers | Claude Code (0.1, 2.1) |
| `src/mlcost/collectors/` | `base` + `opencost` (2.1), `focus*` (2.2), `synthetic` (2.3), `mlflow_meta` + `prom_usage` (2.4) | Claude Code / Codex |
| `src/mlcost/engine/` | Reconcile, allocate, shared policies, invariants | Claude Code (3.1) |
| `src/mlcost/budgets/` | Forecast, anomaly, PrometheusRule rendering | Claude Code (3.4) |
| `src/mlcost/api/`, `exporter.py` | FastAPI app and `/metrics` | Claude Code (3.3) |
| `src/mlcost/runner.py` | `mlcost run`: collect → reconcile → allocate | Claude Code (2.4, 3.1) |
| `src/mlcost/cli.py` | `mlcost` CLI (0.1 adds `version`, `migrate`) | Codex (4.3) |
| `src/mlcost/generators/` + `generators/` | Synthetic FOCUS billing with ground truth | Codex (2.3) |
| `workloads/` | Sample trainer and inference images, manifests, generator | Antigravity (1.2) |
| `deploy/kind`, `deploy/platform` | kind config, third-party Helm values | Codex (1.1) |
| `deploy/policies/kyverno/` | Label policy and tests | Claude Code (1.3) |
| `deploy/helm/burnrate/`, `infra/terraform/` | BurnRate chart, Terraform modules | Claude Code (4.4) |
| `dashboards/` | Five Grafana dashboards as JSON | Antigravity (4.1) |
| `alerting/` | Generated and static rules, promtool tests, Alertmanager routes | Claude Code (3.4), Antigravity (4.2) |
| `tests/` | `unit/`, `contract/`, `integration/` (0.1); `property/`, `golden/` (3.2); `e2e/` (5.1) | all |
| `benchmarks/` | Ingest, engine, API and accuracy benchmarks | Codex (5.3) |
| `docs/` | `build-log.md`, `contract-decisions.md`; MkDocs site later | all (6.1 for the site) |
| `.github/` | CI workflows, templates | Codex (5.1) |

`docs/BUILD_PLAN.md` is an internal planning document. It is deliberately kept out of Git, so
ask the maintainer for it. Where it and `contracts/` disagree, **`contracts/` wins**; every
difference is explained in `docs/contract-decisions.md`.

## 3. The contract (frozen)

The contract is `contracts/labels.md`, `contracts/schema.sql`, `contracts/openapi.yaml`,
`contracts/metrics.md`, `contracts/focus_columns.md` and `src/mlcost/models.py`.

- **Do not change it** except in a PR titled `contract: <what>`, authored through Claude Code,
  with a `CHANGELOG.md` entry under **Contract** and a new section in
  `docs/contract-decisions.md`.
- Codex and Antigravity never edit these files. If you need a change, write the request in
  your PR body or in `docs/e2e-findings.md`: what you need, why, and the smallest change that
  would work.
- `tests/contract/` fails when the SQL, Python, OpenAPI and markdown files drift apart. Never
  weaken or skip a contract test to make a change pass; change the contract properly instead.
- Schema evolution is **additive and idempotent**: `CREATE ... IF NOT EXISTS`,
  `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, `CREATE OR REPLACE VIEW`. Never `DROP` in
  `schema.sql`. Apply it with `mlcost migrate` (or `mlcost.db.migrate`).

Quick references: @contracts/labels.md · @contracts/schema.sql · @contracts/metrics.md ·
@contracts/openapi.yaml · @contracts/focus_columns.md · @docs/contract-decisions.md

## 4. Money, time and labels

**Money is `Decimal` in Python and `NUMERIC` in SQL. Never `float`, never `REAL` or
`DOUBLE PRECISION`.**

- Use the `Money` type from `mlcost.models` for every USD amount (6 decimal places; budgets
  are `BudgetAmount`, 2 places). It rejects values that do not fit exactly. It never rounds
  silently. It also rejects every `float` (a JSON number with a fraction, an unquoted YAML
  decimal): pass strings or `Decimal`.
- Round only with `mlcost.models.to_money` (`ROUND_HALF_EVEN`), once, at the boundary where
  precision is lost (parsing an OpenCost float, dividing a shared pool).
- Convert external floats with `to_money(x)`, the one place a float is accepted, never
  `Decimal(x)`. Never do arithmetic on floats and then convert.
- Money derived in SQL is rounded with `mlcost_round_half_even(value, 6)`, and a derived
  quotient with `mlcost_div_round_half_even(numerator, denominator, 6)`, never `ROUND` (ties
  away from zero) or a plain `/` (which pre-rounds the quotient).
- When splitting an amount, use the largest-remainder method so the parts sum exactly to the
  whole.
- In JSON, money is a fixed-point string (`"12.500000"`). Display-currency amounts
  (`*_display`, 2 places) are for humans only; never sum or store them.
- Storage is USD. `billing_currency` other than `USD` is not allocated in v0.1 (see
  `contracts/metrics.md`).

**Time:** every `datetime` is timezone-aware UTC (`UtcDatetime`), every `date` is a UTC day,
every SQL timestamp is `TIMESTAMPTZ`. `mlcost.db.connect` / `create_pool` pin the session
`TimeZone` to UTC. Ruff rule `DTZ` forbids naive `datetime.now()`.

**Labels:** `ml-model`, `ml-experiment`, `ml-team`, `ml-stage` (+ optional `ml-run-id`,
`ml-env`), identical on Kubernetes, AWS and GCP. Values match
`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`. See `contracts/labels.md`.

## 5. The cost conservation invariant

For every UTC day the engine allocates:

```
| SUM(allocated_costs.amount_usd for the day) − conservation input(day) | ≤ 0.01 USD
```

The exact definition of the input (which billing rows and which OpenCost components count,
and how nothing is counted twice) is in `contracts/metrics.md`. Rules:

- Shared, idle and unattributable cost is **never dropped or hidden**. It goes to spread rows,
  `__shared__` or `__unallocated__` with a reason.
- A day that fails the check is rolled back, the engine run is marked `failed`, and
  `mlcost_engine_conservation_drift_usd` rises.
- Any PR touching `engine/` must keep the Hypothesis conservation test green. Never lower its
  example count to make it pass.

## 6. Commands

```bash
uv sync --all-extras            # install everything from uv.lock (Python 3.12)
uv run pytest                   # unit + contract + integration (integration needs Docker)
uv run pytest -m "not integration and not e2e"   # no Docker needed
uv run ruff check .             # lint (E, F, I, B, UP, SIM, DTZ; line length 100)
uv run ruff format --check .    # formatting
uv run mypy src                 # strict typing
uv run mlcost --help            # the CLI
uv run mlcost migrate           # apply contracts/schema.sql (needs MLCOST_DATABASE_URL)
make check                      # lint + format check + mypy + tests
make up / make e2e              # local platform and end-to-end (added by tasks 1.1 and 5.1)
```

Integration tests start a throwaway `postgres:17` container with testcontainers, or use
`MLCOST_TEST_POSTGRES_URL` when set (a role that may `CREATE DATABASE`; each test creates and
drops its own database).

Run before every PR:

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest -m "not e2e"
```

## 7. Branches, PRs and handoffs

**Branches by tool:** `cc/*` (Claude Code), `codex/*` (Codex), `agy/*` (Antigravity). Never
two tools on one branch at the same time.

**Every change goes through a PR, reviewed by a different tool than its author:**

| Author | Reviewer | How |
| --- | --- | --- |
| Claude Code | Codex | `codex exec "Review PR #N: run gh pr diff N, check it against AGENTS.md and contracts/, list bugs, money/rounding issues and missing tests"` |
| Codex | Claude Code | `Review PR #N with gh pr diff N against AGENTS.md, contracts/ and BUILD_PLAN.md section 9` |
| Antigravity | Claude Code | Claude Code reviews, then the maintainer merges |

**Rules:**

1. Start every session by reading `AGENTS.md`.
2. Keep CI green. No merge with failing checks. If a tool fails to get CI green twice, hand the
   failing log to another tool.
3. **Bugs flow one way.** Antigravity and Codex find and document bugs; Claude Code fixes them,
   with a failing test first. Codex may add failing tests marked
   `@pytest.mark.xfail(reason=..., strict=True)` for Claude Code to fix.
4. Stay inside your task. A stub raising `NotImplementedError("Task X.Y: ...")` belongs to
   task X.Y. Keep its signature (parameters may be appended, never renamed or reordered;
   `tests/contract/test_interfaces.py` checks this).
5. **Every merged PR adds one line to `docs/build-log.md`**: `PR #N | tool | task ID | points`.
   Use the real PR number once it exists; never guess one.
6. PR bodies list: what changed, contract impact (none, or the `contract:` PR), how it was
   verified (commands and results), and open questions.

**Parallel lanes** (safe at the same time):

- Lane A, Claude Code: 0.1 → 1.3 → 2.1 → 2.4 → 3.1 → 3.3 → 3.4 → 4.4 → 5.5 → 6.3
- Lane B, Codex: 1.1 → 2.2 → 2.3 → 3.2 → 4.3 → 5.1 → 5.2 → 5.3
- Lane C, Antigravity: 1.2 → (waits for 3.3) → 4.1 → 4.2 → 5.4 → 6.1 → 6.2

**Effort split** (100 points): Claude Code 40% · Antigravity 30% · Codex 30%. Claude Code
writes the parts where a mistake means wrong money. Codex builds well-fenced modules and tries
to break Claude Code's code with tests. Antigravity proves it in the real UI and makes it
visible.

## 8. Testing expectations

| Layer | Where | Proves |
| --- | --- | --- |
| Unit | `tests/unit/` | Each function on hand-built input |
| Contract | `tests/contract/` | SQL, Python, OpenAPI, metrics, labels and FOCUS files agree; interfaces keep their signatures |
| Integration | `tests/integration/` | Real PostgreSQL 17: migrations, constraints, views, transactions |
| Property | `tests/property/` (marker `property`) | Conservation, idempotence, monotonicity on random input |
| Golden | `tests/golden/` (marker `golden`) | Full scenarios against independently computed output |
| E2E | `tests/e2e/` (marker `e2e`) | The whole stack on kind |

- New behaviour comes with tests in the same PR; a bug fix comes with a test that failed first.
- Targets: coverage ≥ 85% overall and ≥ 95% on `src/mlcost/engine`; conservation drift ≤
  $0.01 on every day.
- Never weaken lint, typing or tests to get a green result: no new `# type: ignore`,
  `# noqa`, skipped tests or lowered thresholds without a written reason in the PR.
- Tests that need Docker are marked `integration` and must skip cleanly without it.

## 9. Secrets and data hygiene

- **Never commit** secrets, `.env` files, kubeconfigs, Terraform state, cloud credentials,
  webhook URLs or billing exports. `.gitignore` covers the usual paths; check `git status`
  before every commit anyway.
- `database_url` and `admin_token` come from the environment (`MLCOST_DATABASE_URL`,
  `MLCOST_ADMIN_TOKEN`), populated from Kubernetes Secrets. They are `SecretStr` and must
  never be logged or echoed in errors.
- Never paste secrets into a prompt for any tool. Discord webhooks, DB passwords and cloud
  keys go into Kubernetes Secrets or the maintainer's shell.
- SQL is always parameterised. Identifiers are composed with `psycopg.sql.Identifier`, never
  f-strings.
- Never put `pod`, `run_id`, `resource_id` or other high-cardinality values on Prometheus
  labels (see `contracts/metrics.md`).
- No cloud resources and no cloud spend in Phases 0 to 6. Phase 7 needs budget alerts first
  and `terraform destroy` the same day.
