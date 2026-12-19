# Contract decisions (task 0.1)

This file records every place where the v1 contract in `contracts/` and `src/mlcost/models.py`
differs from the original build plan (section 8), and why. Each resolution is enforced by a
test in `tests/contract/` or `tests/integration/`. Later changes go through `contract:` PRs and
add a section at the bottom.

## Resolved inconsistencies

| # | Plan said | Problem | Resolution |
| --- | --- | --- | --- |
| 1 | `CREATE INDEX cli_day_idx ON cost_line_items ((charge_period_start::date))` | `timestamptz::date` depends on the session `TimeZone`, so PostgreSQL rejects it: *"functions in index expression must be marked IMMUTABLE"* (verified on PostgreSQL 17.12). It would also give non-UTC days. | Index `((charge_period_start AT TIME ZONE 'UTC')::date)` as `cost_line_items_utc_day_idx`, plus a btree on the charge period. |
| 2 | `allocated_costs.run_id BIGINT` (engine run) next to `ml_runs.run_id TEXT` (MLflow run) | Same name, different meanings and types: an easy join bug. | `run_id` always means an MLflow run. The engine's key is `engine_run_id` in `engine_runs`, `allocated_costs` and `unallocated_details`, with a foreign key. |
| 3 | Reconciliation factor = billed node cost ÷ *all* OpenCost cost on the node, then only CPU, GPU and RAM are scaled | The scaled amounts no longer sum to the bill, which breaks conservation. | Denominator = CPU + GPU + RAM cost (an instance bill covers compute and memory). Clamping residuals go to `__unallocated__`, reason `reconciliation_residual`. |
| 4 | `normalise_focus_frame(...) -> list[CostLineItem]` (section 8.3), but task 2.2 also returns a dead-letter list | Two incompatible signatures. | Returns `FocusNormaliseResult(items, rejected)`, defined in `collectors/focus.py`. |
| 5 | `CollectResult`, `Spike`, `EngineConfig` used in signatures but never defined | Parallel tasks would invent different shapes. | `CollectResult` and `Spike` in `models.py`; `EngineConfig` in `config.py`. |
| 6 | Section 9 keeps unallocated namespaces "in a side table"; `/v1/unallocated` returns top offenders | No such table in the schema. | New table `unallocated_details`, which itemises the same money (a second invariant: it sums to the `__unallocated__` rows). |
| 7 | Task 2.1 marks today's partial day "provisional" | No column for it. | `k8s_allocations.provisional BOOLEAN`. |
| 8 | `engine_runs.status` is `'ok' \| 'failed'` | The row is inserted before the run finishes. | Adds `running`. |
| 9 | Task 3.4 adds a spike gauge "via a contract: note" | That forces a contract PR in the middle of phase 3. | `mlcost_cost_spike_ratio{model}` reserved now in `metrics.md`. `detect_spikes` gains `min_daily_usd` (from 3.4's own spec). |
| 10 | Cost per metric point uses "an MLflow metric named in config" | Config 8.5 has no such key. | `experiments.quality_metric` and `experiments.higher_is_better` added to `mlcost.yaml`. |
| 11 | `conservation input` = "billing total for the tracked accounts" | Ambiguous for nodes without billing rows, for PV/LB/network, and with reconciliation off, where node rows and OpenCost estimates would both count. | Exact definition in `contracts/metrics.md`: every billing dollar counts once; node rows replace OpenCost CPU/GPU/RAM when reconciling and are excluded when not; OpenCost components count only when unmatched; `total_cost` is never used. |
| 12 | Free-text `source`, `scope_type`, `charge_category`, `stage`, `env`, `channels` | Typos would silently create new categories. | Python `StrEnum`s plus named SQL `CHECK` constraints; contract tests keep the two equal. |
| 13 | Label rule "lowercase, a-z0-9-, ≤ 63" | Allows `-x-`, which Kubernetes rejects as a label value. | `^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`, the intersection of Kubernetes, AWS and GCP rules. Used by SQL, Python, OpenAPI, and (task 1.3) Kyverno. |
| 14 | `allocated_costs` rows of four kinds (direct, spread, shared kept, unallocated) described only in prose | Nothing stops an `__unallocated__` row without a reason, or a spread row with an experiment. | `allocated_costs_row_kind_chk` in SQL and `AllocatedCost._row_kind` in Python enforce the four kinds. |
| 15 | Money as `Decimal` | Pydantic accepts floats and arbitrary precision; PostgreSQL silently rounds a 7th decimal (verified). | `Money` type: exact 6 places or a validation error, floats only via `repr` (float arithmetic results are rejected), fixed-point strings in JSON. Rounding only through `to_money` (`ROUND_HALF_EVEN`). |
| 16 | Timestamps | Naive datetimes would be read in the server's zone. | `UtcDatetime` rejects naive values and normalises to UTC; every connection pins `TimeZone=UTC`; views compute "today" with `now() AT TIME ZONE 'UTC'`. |
| 17 | FOCUS alias table in markdown only | Code cannot reliably import a markdown table, and the two would drift. | `FOCUS_COLUMN_ALIASES` in `models.py` plus the markdown table; a contract test keeps them identical. |
| 18 | `generators/synthetic_billing.py` at the repository root | The installed CLI (`mlcost gen-billing` in the container) cannot import code outside the package. | Implementation in `src/mlcost/generators/synthetic_billing.py`; the root file is a script shim. |
| 19 | Branding | The plan says `ml-cost-tracker`. | Project and chart are **BurnRate** (`deploy/helm/burnrate/`, image `ghcr.io/abbasahamed/burnrate`); the Python package, CLI and kind cluster stay `mlcost`. |

## Design ambiguities flagged for the owners

These are decided provisionally in the contract, but the owning task should confirm them with
real data and raise a `contract:` PR if the decision does not hold.

1. **Multi-day billing rows** (monthly storage, purchases) are prorated across UTC days by
   seconds, with largest-remainder rounding. Alternative: book them on their start day.
   Owner: 3.1, checked by Codex in 3.2.
2. **PV, network and LB matching to billing rows.** The contract says a matched billing row is
   consumed and never allocated again, but how to match (EBS volume IDs, LB ARNs) needs real
   OpenCost and AWS data. Until 3.1 implements matching, real-cloud mode can count an untagged
   EBS volume both as an OpenCost `pv_cost` and as `untagged_cloud_resource`. This does not
   affect the local or synthetic demo. Owner: 3.1 (Phase 7 to verify).
3. **Non-USD billing.** v0.1 fails a day that contains non-USD rows. Supporting it needs an
   exchange-rate source and a contract change.
4. **Tax** stays as one `__shared__` row (`cost_type=other`) and is not spread. Spreading tax
   proportionally is a policy choice the plan does not make.
5. **Spread-row dimensions.** `proportional` carries the recipient's team, stage and env;
   `even` carries only the team. Experiment cost therefore excludes shared cost, while model,
   team and serve-stage unit costs include it.
6. **Experiment ↔ MLflow join is by name.** If two models reuse one experiment name, their
   runs merge in `v_experiment_cost`. The label docs tell users to keep names unique.
7. **FOCUS aliases** for pre-1.0 and newer column names come from the specification history
   and must be checked against a real AWS export in task 2.2.
8. **`pct_spent` and `pct_forecast` are floats** (ratios, not money) to match the plan. The
   SQL view returns them as `NUMERIC(…,2)`.
