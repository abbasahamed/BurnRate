# Metrics and the conservation invariant

> **Contract.** Changes need a PR titled `contract: ...` authored through Claude Code, plus a
> `CHANGELOG.md` entry. `tests/contract/test_metrics_contract.py` checks the naming and
> cardinality rules below. Once the exporter exists (task 3.3), a contract test also checks
> that it exposes exactly this table.

This file defines two things: the Prometheus metrics BurnRate exposes on `/metrics`, and the
cost conservation invariant that every engine run must satisfy.

## Prometheus metrics

<!-- contract-table:metrics -->
| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `mlcost_allocated_cost_usd` | gauge | `model`, `experiment`, `team`, `stage`, `env`, `cost_type` | Month-to-date (UTC) allocated cost |
| `mlcost_allocated_cost_daily_usd` | gauge | `model`, `team`, `stage` | Yesterday's (UTC) allocated cost, for spike rules |
| `mlcost_unallocated_cost_usd` | gauge | `reason` | Month-to-date unallocated cost |
| `mlcost_unallocated_ratio` | gauge | | Unallocated ÷ total cost, yesterday (UTC) |
| `mlcost_budget_amount_usd` | gauge | `budget_id`, `scope_type`, `scope_value` | Budget size for the period |
| `mlcost_budget_spent_usd` | gauge | `budget_id`, `scope_type`, `scope_value` | Spent this period |
| `mlcost_budget_forecast_usd` | gauge | `budget_id`, `scope_type`, `scope_value` | Forecast spend at period end |
| `mlcost_cost_per_1k_requests_usd` | gauge | `model` | Serve-stage cost ÷ requests × 1000, yesterday; absent when requests < 100 |
| `mlcost_cost_spike_ratio` | gauge | `model` | Yesterday's cost ÷ median of the previous 7 days; drives `MLCostDailySpike` (task 3.4) |
| `mlcost_ingest_last_success_timestamp_seconds` | gauge | `source` | Unix time of the last successful ingest per source |
| `mlcost_ingest_rows_total` | counter | `source` | Rows ingested since process start |
| `mlcost_engine_conservation_drift_usd` | gauge | | Largest per-day drift in the last engine run |
| `mlcost_engine_run_duration_seconds` | histogram | | Engine run wall time |
<!-- /contract-table:metrics -->

### Rules

- **Prefix:** every metric starts with `mlcost_`.
- **Units:** money metrics end in `_usd` and are always USD. Display-currency conversion
  happens in Grafana and the API, never in metric values. Durations end in `_seconds`,
  timestamps in `_timestamp_seconds`, counters in `_total`.
- **Label values** use the same vocabulary as `allocated_costs`: `model` can be
  `__shared__` or `__unallocated__`, empty dimensions are the empty string, `cost_type` and
  `reason` use the enum values in `mlcost.models`.
- **Cardinality:** the labels `run_id`, `engine_run_id`, `pod`, `resource_id`, `resource`,
  `namespace`, `node` and `provider_id` are **forbidden** on every metric. That detail stays
  in PostgreSQL (`unallocated_details`, `k8s_allocations`). `experiment` is allowed only on
  `mlcost_allocated_cost_usd`, which resets every month.
- **Freshness:** gauges are computed from PostgreSQL on scrape, cached for at most 60 s.
- `mlcost_cost_spike_ratio` was reserved now so task 3.4 needs no contract change. It is
  absent for models below `anomaly.min_daily_usd`.

## Cost conservation invariant

For every UTC day `d` that an engine run allocates:

```
| SUM(allocated_costs.amount_usd WHERE day = d)  -  input(d) |  <=  conservation_tolerance_usd
```

The default `conservation_tolerance_usd` is `0.01`, which is also its **maximum**:
`EngineConfig` rejects anything larger (a stricter value is allowed). The engine works in
`Decimal` with 6 places and uses the largest-remainder method when it spreads amounts, so in
practice the drift is exactly zero. The tolerance exists only to absorb proration of
multi-day billing rows.

**Interfaces.** `engine.allocate.allocate(...)` returns an `AllocationResult`: the day's
`facts` (`allocated_costs` rows), the matching `details` (`unallocated_details` rows), the
engine's own `conservation_input_usd` and `warnings`. The runner writes facts and details in
one transaction. `engine.invariants.check_conservation(day, items, allocs, out,
tolerance_usd, *, cfg)` recomputes `input(d)` from the raw inputs and `cfg` (the cost column
and the reconciliation mode change the answer: for the same day, OpenCost compute 100, billed
80 and effective 60 give 100, 80 or 60) instead of trusting the engine's figure.
`check_unallocated_details(out, details)` checks the second invariant below.

If any day fails, the engine run is marked `failed`, **nothing** is written for that day (the
transaction rolls back), and `mlcost_engine_conservation_drift_usd` rises so
`MLCostConservationDrift` fires.

### Definition of `input(d)`

Let `cost(r)` be `effective_cost` when `engine.use_effective_cost` is true, otherwise
`billed_cost`. Then:

```
input(d) =   SUM over billing rows r overlapping d           of share_d(r) * cost(r)
           - SUM over node billing rows r, if reconcile off  of share_d(r) * cost(r)
           + SUM over pods p on d                            of unmatched_k8s_cost(p)
```

1. **Billing rows.** Every `cost_line_items` row whose charge period overlaps `d`
   contributes `share_d(r) * cost(r)`. `share_d(r)` is the fraction of the row's charge
   period, in seconds, that falls inside `d` (UTC). A row inside one day has share 1. A row
   spanning several days (monthly storage, purchases) is prorated across those days, using
   largest-remainder rounding to 6 places so the daily parts sum exactly to the row.
   `charge_period_end` is exclusive and must be strictly after `charge_period_start`
   (`CostLineItem` and `cost_line_items_period_chk` reject zero-length rows; the FOCUS
   normaliser sends them to the dead-letter list, so they are visible, never silently
   dropped from a day).
   **Tax**, **Credit** and **Adjustment** rows count like any other row (credits are
   negative).
2. **Node billing rows** are rows whose `resource_id` equals a node's `provider_id` in
   `k8s_allocations` on `d`.
   - With `engine.reconcile_nodes: true`, their billed cost **replaces** OpenCost's estimate
     for the CPU, GPU and RAM of the pods on that node. The money appears once, inside the
     reconciled pod amounts.
   - With `engine.reconcile_nodes: false`, they are **excluded** from `input(d)` and logged.
     OpenCost's estimate is used instead, so a node is still never counted twice.
3. **Unmatched Kubernetes cost.** For each pod row (including `__idle__`),
   `unmatched_k8s_cost(p)` is:
   - `cpu_cost + gpu_cost + ram_cost` if the pod's node has no node billing row on `d`, or if
     reconciliation is off (factor 1), and otherwise zero (that money is already in the billing rows);
   - plus `pv_cost + network_cost + lb_cost`, unless the engine matched that component to its
     own billing row. A matched billing row is consumed by the match and **not** allocated
     again as a cloud resource.
   - The engine never uses OpenCost's `total_cost`. That field is audit data only.
4. **Local mode** (no billing source): `input(d)` is the sum of the six OpenCost component
   costs over all pod rows.

### Reconciliation and conservation

For a node with node billing rows on `d`, let `B` be their sum (all matching rows are
aggregated first, credits included) and `C = SUM(cpu_cost + gpu_cost + ram_cost)` over the
node's pods and idle rows. `C` deliberately excludes PV, network and LB cost, because an
instance bill covers only compute and memory.

- **`C > 0`:** `F = clamp(B / C, 0.05, 20)` (a warning is emitted outside `[0.5, 2]`). Each
  pod's CPU, GPU and RAM cost is multiplied by `F`. The signed residual `R = B - F × C` is
  zero unless the clamp applied; it is written to `__unallocated__` with reason
  `reconciliation_residual`, so conservation holds and the mapping problem is visible. `R`
  is negative when the lower clamp lifts the scaled amount above the bill (including a zero
  or negative bill).
- **`C = 0`:** there is no factor. The whole of `B`, whatever its sign, is the residual; a
  zero `B` writes nothing.
- In every case the node's reconciled compute plus its residual equals `B` exactly (before
  6-place largest-remainder rounding, which also preserves the sum).
- Residual rows are the one exception to the "no negative output unless an input is
  negative" property (task 3.2): a positive bill below 5% of the estimate yields a negative
  residual by design.

Worked cases (USD), checked by `tests/contract/test_review_contract.py`:

<!-- contract-table:reconciliation-cases -->
| Case | Compute C | Bill B | Factor F | Reconciled F × C | Residual R |
| --- | --- | --- | --- | --- | --- |
| normal | 100 | 70 | 0.7 | 70 | 0 |
| idle included in C (workload 80 + idle 20) | 100 | 50 | 0.5 | 50 | 0 |
| factor below 0.05 | 100 | 2 | 0.05 | 5 | -3 |
| factor above 20 | 10 | 250 | 20 | 200 | 50 |
| zero bill | 200 | 0 | 0.05 | 10 | -10 |
| negative bill | 100 | -5 | 0.05 | 5 | -10 |
| zero compute, positive bill | 0 | 30 | n/a | 0 | 30 |
| zero compute, zero bill | 0 | 0 | n/a | 0 | 0 |
| zero compute, negative bill | 0 | -4 | n/a | 0 | -4 |
<!-- /contract-table:reconciliation-cases -->

### Currency

`allocated_costs.amount_usd` is USD. The v0.1 engine allocates only `cost_line_items` rows
with `billing_currency = 'USD'`. A day containing any non-USD row fails with a clear message.
It never converts with a guessed exchange rate. Multi-currency support needs a `contract:` PR
that adds an exchange-rate source.

### Where each input lands

| Input | Output row |
| --- | --- |
| Pod with a valid `ml-model` | direct rows, `source=opencost`, cost types `compute_cpu`, `compute_gpu`, `memory`, `storage` (PV), `network` (network + LB) |
| Pod with an invalid `ml-model` | `__unallocated__`, reason `invalid_label` |
| `__idle__` row, or pod in `engine.shared_namespaces` | shared pool of its (day, cluster) |
| Other pod without `ml-model` | `__unallocated__`, reason `missing_label` |
| Non-node billing row with a valid `ml-model` tag | direct row, `source` = the billing source, `cost_type` from `service_category` |
| Non-node billing row without one | `__unallocated__`, reason `untagged_cloud_resource` |
| Cluster-level fee naming a cluster (e.g. control plane) | shared pool of that cluster |
| Tax row | `__shared__`, `cost_type=other`, kept (not spread) |
| Credit row matching a resource | reduces that resource's amount |
| Credit row matching nothing | `__shared__`, `cost_type=other` |
| Shared pool, policy `proportional` / `even` | spread rows on active models (`cost_type=shared`) |
| Shared pool, policy `none`, or no active model that day | one `__shared__` row per source |

**Spread rows** always have `experiment = ''` and carry the recipient's `team`.
Zero or negative weights take no share; with no positive weight left the pool stays
`__shared__`. Rounding is largest-remainder with a deterministic tie-break (see
`engine/shared.py`). With
`proportional`, recipients are the distinct (`model`, `team`, `stage`, `env`) groups with
direct Kubernetes cost on that cluster-day, weighted by that cost, so serve-stage unit costs
include their share. With `even`, the pool is split equally per model; `team` is the model's
team with the most direct cost that day, and `stage` and `env` are empty, so evenly spread
cost is **not** part of serve-stage unit costs (`v_cost_per_1k_requests`).

Every `__unallocated__` dollar is also itemised in `unallocated_details` (by namespace and
resource). For each (day, reason, source) the itemised sum equals the `allocated_costs` sum,
which is a second invariant the engine checks.
