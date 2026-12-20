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
| 15 | Money as `Decimal` | Pydantic accepts floats and arbitrary precision; PostgreSQL silently rounds a 7th decimal (verified). | `Money` type: exact 6 places or a validation error, fixed-point strings in JSON. **No floats at all** (revised in 0.1A, R1): a JSON number or YAML decimal is a binary float that may already have lost digits. Rounding only through `to_money` (`ROUND_HALF_EVEN`), the one function that accepts a float. |
| 16 | Timestamps | Naive datetimes would be read in the server's zone. | `UtcDatetime` rejects naive values and normalises to UTC; every connection pins `TimeZone=UTC`; views compute "today" with `now() AT TIME ZONE 'UTC'`. |
| 17 | FOCUS alias table in markdown only | Code cannot reliably import a markdown table, and the two would drift. | `FOCUS_COLUMN_ALIASES` in `models.py` plus the markdown table; a contract test keeps them identical. |
| 18 | `generators/synthetic_billing.py` at the repository root | The installed CLI (`mlcost gen-billing` in the container) cannot import code outside the package. | Implementation in `src/mlcost/generators/synthetic_billing.py`; the root file is a script shim. |
| 19 | Branding | The plan says `ml-cost-tracker`. | Project and chart are **BurnRate** (`deploy/helm/burnrate/`, image `ghcr.io/abbasahamed/burnrate`); the Python package, CLI and kind cluster stay `mlcost`. |

## Design ambiguities flagged for the owners

These are decided provisionally in the contract, but the owning task should confirm them with
real data and raise a `contract:` PR if the decision does not hold.

1. **Multi-day billing rows** (monthly storage, purchases) are prorated across UTC days by
   seconds, with largest-remainder rounding. Alternative: book them on their start day.
   Zero-length rows are now rejected (0.1A, R4). Owner: 3.1, checked by Codex in 3.2.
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
6. **Experiment ↔ MLflow join** is by experiment name **and** model since 0.1A (R11); runs
   without an `ml-model` tag are not attributed (`contracts/labels.md`). Owner: 1.2 (tag every
   run), 2.4 (collector).
7. **FOCUS aliases** for pre-1.0 and newer column names come from the specification history
   and must be checked against a real AWS export in task 2.2.
8. **`pct_spent` and `pct_forecast` are floats** (ratios, not money) to match the plan.
   `v_budget_status` returns only `pct_spent` (`NUMERIC`, 2 places); `pct_forecast` is
   computed in Python with the forecast (task 3.4). Money comparisons (threshold breaches)
   use `NUMERIC`/`Decimal`, never the float ratios.

## Task 0.1A: independent review corrections

Resolutions of the Codex review of `19d411a` (finding IDs BR-REVIEW-001 to 018). Regression
tests live in `tests/unit/test_review_fixes.py`, `tests/contract/test_review_contract.py` and
`tests/integration/test_review_fixes_db.py`, named after the finding.

| # | Finding | Resolution |
| --- | --- | --- |
| R1 | 005: a JSON number or unquoted YAML decimal lost digits before validation (`999999999999.123456` became `…123400`; pydantic's own `Decimal` JSON parsing loses them too) | Every contract `Decimal` type (money, rates, quantities, display amounts) rejects `float` input. Integers and strings are exact. `to_money` stays the one explicit float boundary for collectors. Example YAML quotes its decimals. |
| R2 | 006: `to_money` could round `999999999999.9999995` up to 13 integer digits | The integer-digit limit is checked again after rounding. |
| R3 | 002: two nodes' `__idle__` rows collided on the primary key | `k8s_allocations.node` is `NOT NULL DEFAULT ''` and part of the key `(day, cluster, namespace, pod, node)`. Existing development databases keep the old key (`CREATE TABLE IF NOT EXISTS` does not alter it); no released database exists, so recreate them. |
| R4 | 004: a zero-length billing row had no day | `charge_period_end > charge_period_start` in Python and SQL; the FOCUS normaliser dead-letters such rows (`contracts/metrics.md`). |
| R5 | 003: zero compute denominator undefined; signed residual conflicted with task 3.2 | `C = 0` puts the whole bill in the residual; `R = B − F·C` is signed; residual rows are exempt from the no-negative-output property. Worked cases in `contracts/metrics.md`, checked by a contract test. |
| R6 | 007: SQL `ROUND` rounds ties away from zero | `mlcost_round_half_even(value, places)` in `schema.sql`, used by `v_cost_per_1k_requests`; tested against `to_money` on positive and negative ties. Ratios (`unallocated_ratio`, `pct_spent`) are not money and keep `ROUND`. |
| R7 | 008: `conservation_tolerance_usd` accepted any amount | Bounded to `[0, 0.01]`. |
| R8 | 009: response models could emit `"1"` for a display amount and `source: mlflow` | `DisplayAmount` validates exactly 2 places and serialises `"1.00"`; `CostGroup.source` accepts allocation sources only. Serialised responses are validated against `openapi.yaml` with `jsonschema` (new dev dependency). |
| R9 | 010: `Quantity` allowed 18 integer digits for `NUMERIC(18,6)` columns | `Quantity` (12 digits) for Kubernetes quantities, `LargeQuantity` (18 digits) for `consumed_quantity`. |
| R10 | 012: `allocate` returned facts only; the checker had no config | `allocate(...) -> AllocationResult(day, facts, details, conservation_input_usd, warnings)`. `check_conservation(..., tolerance_usd, *, cfg)` (keyword-only, appended, planned order kept) recomputes `input(d)` independently. New stub `check_unallocated_details(out, details)`. |
| R11 | 011: experiment runs of another model were attributed | `v_experiment_cost` matches runs on (experiment name, model). |
| R12 | 013: GCP standard export has no resource identity | Detailed export required when GKE clusters are tracked; canonical providerID forms documented in `focus_columns.md`; normalisation is task 2.2. |
| R13 | 014: checksum docs overstated drift detection | Docstrings say it identifies the last applied schema file, not the live catalogue. |
| R14 | 015: SQL accepted budgets the model rejects | `budgets_id_chk`, `budgets_scope_value_chk`, and a NULL-element check on thresholds. Sorting and de-duplication remain canonicalisation in `Budget` (task 3.4 sync). |
| R15 | 016: test SQL built with f-strings | Identifiers through `psycopg.sql.Identifier`, values as parameters. |
| R16 | 017: example config held a credential URL | Removed. `load_config` refuses `database_url` and `admin_token` in YAML; they come from the environment only. |
| R17 | 018: documentation drift | README conservation wording, Parquet exception narrowed to `tests/golden/`, `pct_forecast` note, even-spread stage note, true largest-remainder definition with tie-break (the plan's "leftover to the largest recipient" wording is a different algorithm), `gen-billing` owned by task 2.3. |
| R18 | 001: migration errors echoed secrets (`input_value={'admin_token': …}`) | `mlcost.cli.safe_error`: validation errors by field and message only, YAML errors by position only, every other message with all known secret values (including URL passwords) replaced by `***`. |

## Task 0.1C: re-review residuals (BR-REVIEW-001, 007, 009)

The Codex 0.1B re-review confirmed 15 findings closed and found these three incomplete.
Regression tests: `tests/unit/test_final_fixes.py`, `tests/contract/test_final_api_contract.py`,
`tests/integration/test_sql_rounding_exact.py`.

| # | Residual | Resolution |
| --- | --- | --- |
| R18b | 001: redaction missed a query-string password (`?password=…%xx`), lowercase env names (`mlcost_database_url`), and YAML problem text (an undefined alias quotes its name) | Redaction removed. `mlcost migrate` reports each stage with fixed, allowlisted text: validation errors by field plus the message only for pydantic error types whose messages never hold input (others by type code); YAML by line and column only; the URL is pre-checked with `conninfo_to_dict` and a numeric-port check, then connection errors map to categories by exception class and libpq's English message, matched but never printed (malformed URL, authentication failed, database does not exist, unreachable; a localised server falls back to "unreachable"); schema errors by class and SQLSTATE. No driver text is ever printed, so the env name's case no longer matters. `ConfigError` marks mlcost's own config messages. |
| R6b | 007: `serve_cost * 1000 / requests` was rounded by `/` before the half-even helper saw it (16 of 40 near-ties off by one microdollar) | `mlcost_div_round_half_even(numerator, denominator, places)`: exact `div`/`mod` on the NUMERIC numerator scaled by 10^places (no BIGINT), one unit away from zero when 2·|r| > |d| or on an exact tie with an odd quotient, symmetric in sign. `mlcost_round_half_even` now delegates to it. The view uses it. Checked through the view against a 90-digit Decimal reference: Codex's 40 targeted near-ties, the 176-case grid and the mandatory examples, 0 mismatches. |
| R8b | 009: `UnallocatedOffender.source` accepted any source; `ModelDetail.requests` accepted −1; `DisplayAmount` capped at 18 integer digits rejected valid Money × Rate products | `AllocationSource` annotated type on the offender; `requests ≥ 0` (null and 0 allowed); display range 24 integer digits (12 + 12), and `to_display_amount` multiplies in a 40-digit context so the product is exact before the single half-even quantize (the 28-digit default double-rounded `…696.29` to `…696.28`). Serialised responses validated against the OpenAPI components, and invalid payloads rejected by both. Stale float wording in the `models.py` overview corrected. |

## Task 1.3: Kyverno enforcement of the label contract

These interpret, and do not change, `contracts/labels.md`.

| # | Question | Decision |
| --- | --- | --- |
| K1 | The plan asks for a `kyverno.io/v1` ClusterPolicy | Kyverno 1.20 (chart 3.10.0, the version installed by task 1.1) no longer executes `kyverno.io` policy types. The policies are CEL `ValidatingPolicy` resources (`policies.kyverno.io/v1`) with `validationActions: [Deny]` (enforce) or `[Audit]`, and `autogen.podControllers` for Deployments, StatefulSets, Jobs and CronJobs. |
| K2 | One policy or one per label | One `ValidatingPolicy` per rule (`require-ml-model`, `require-ml-team`, `require-ml-stage`, `require-ml-experiment`, `validate-ml-env`), all in `require-ml-labels.yaml`, so each rejection names the exact label and each rule is tested on its own. |
| K3 | Is `ml-env` checked | Yes, only when set: `dev`, `staging` or `prod`, as the contract's value rules say. `ml-run-id` is not checked. `ml-experiment` follows the value pattern whenever it is set, and is required for `train` and `eval`. |
| K4 | UPDATE requests | Re-checked only when they change labels, so controllers can finish Pods that existed before the policy (for example removing Job finalizers). |
| K5 | What ml-sandbox reports | Missing labels are not reported, because unlabelled sandbox workloads are the deliberate unallocated-cost demo. The Audit policies report BurnRate keys spelled cloud-style (`ML_MODEL`, `ml_team`, `Ml-Stage`) and BurnRate values that break the contract. |

## Task 2.1: OpenCost collector

These interpret, and do not change, the contract. Evidence: `tests/fixtures/opencost/` (real
OpenCost 1.122.0 responses from `kind-mlcost`).

| # | Question | Decision |
| --- | --- | --- |
| C1 | Idle row identity | `pod = namespace = "__idle__"`, `node = properties.node` or `""`. OpenCost 1.122 returns **one** cluster-level idle row and ignores `idleByNode=true`, so on kind there is one idle row per day with `node = ''`. The collector keeps one row per node if a later OpenCost supplies them. Reconciliation (3.1) must not assume per-node idle exists. |
| C2 | Node `provider_id` form | OpenCost reports `kind://docker/<cluster>/<node>`; `contracts/focus_columns.md` and the synthetic generator use `kind://<node>`. The collector normalises to `kind://<node>`. AWS and GCP ids are stored as reported. |
| C3 | Query shape | `aggregate=namespace,pod&accumulate=true`, not `aggregate=pod`: the latter names rows by pod only, so two same-named pods in different namespaces would merge. The configured `cluster` is the identity; OpenCost's own `properties.cluster` is ignored. |
| C4 | Re-collecting a day | Replaces that (day, cluster) in one transaction (rows missing from the new response are deleted), because `node` is part of the key and a pod seen under a new node would otherwise be counted twice. An **empty** response deletes nothing. |
| C5 | Watermark | `ingest_watermarks.last_success_at` = the instant ingested up to, never past the day just committed, never moved backwards; the cursor holds `cluster`, `through_day`, `provisional`, `empty_days`. Rows and watermark commit together per UTC day. |
| C6 | Provisional | One fetch instant per day snapshot, read before the request; the day is complete only if it ended at least 10 minutes before it (`SETTLE_S`). Row flags, `provisional_days`, the cursor and `last_success_at` (= the snapshot cutoff, never past the day) all derive from it, so a commit after midnight cannot finalise a day fetched before. The watermark itself is the resume point (see C11), so a runner that simply resumes at it re-collects an unsettled day. |
| C7 | Label keys | The six contract keys are mapped back from `ml_x` / `label_ml_x` (exact hyphenated key wins a collision). Other keys are stored as OpenCost sent them. |
| C8 | Two collectors replacing the same day | A transaction-scoped advisory lock on (cluster, day) serialises the stale-row delete and the insert, and a snapshot fetched earlier than the stored one (`ingested_at` = snapshot fetch instant, NTP-synchronised clocks assumed) is dropped. The unique key includes `node`, so the database alone could not arbitrate (review of PR #8, finding 1). |
| C9 | Allocation window vs pod lifetime | `window` is the enclosing query window: exactly the requested UTC day, also for a day in progress. `start`/`end` is the pod's lifetime and only has to lie inside it. Anything else is rejected before any write (review finding 3). |
| C10 | `k8s_allocations.ingested_at` | For OpenCost it is the snapshot's fetch instant (not the commit time); it orders snapshots of one day. |
| C11 | OpenCost watermark = earliest unsettled instant | `ingest_watermarks` has one row per source, so the cursor now holds per-cluster state: `clusters[<cluster>] = {through, pending}`. `pending` maps each requested day that is not yet settled to its progress instant (null = never stored). **Every requested day is registered pending in a short transaction before any fetch**; a settled commit removes it and raises `through`; a provisional commit (also an empty one) keeps it with its cutoff as progress. `last_success_at` = the minimum over clusters of `min(through, pending progress)`, written non-monotonically under a source-wide advisory lock (lock order: day lock, then watermark lock). So a later day committing first, a crash, a failed fetch, a late commit behind newer progress, or the clock crossing the settlement boundary mid-request can never move it past an unfinished day, and no runner lookback is needed. The old top-level keys (`cluster`, `through_day`, `provisional`, `empty_days`) still describe the last write. A day already behind a cluster's settled frontier is re-collected without being reopened, so a failed refresh leaves the watermark unchanged. Cost: a backfill that fails leaves the watermark at its start, so the next runner pass redoes it. |
| C12 | Each supplied window or lifetime endpoint is validated | Every supplied `window.start`/`window.end` must be a timezone-aware RFC 3339 string equal to the requested day's start/end; every supplied `start`/`end` lifetime value must be a string inside the day and `start <= end`. A key that is present but null, boolean, numeric, empty or malformed is rejected (no truthiness test); an absent key is allowed. Rejection happens before any write. |
| C13 | OpenCost history protection | A finalised stored day (all rows non-provisional) is **not replaced** when the new response shows less history: any of cpu core-hours, GPU-hours or RAM byte-hours fell by more than the tolerance (default 5 %), or more than that share of the stored pods is missing; idle rows and **money are ignored**, so price and cost corrections still go through. A deployment can also declare `history_floor` (the earliest instant its metrics history is trusted from, for example the Prometheus switch time): every day starting before it is protected whatever the numbers say, because a requested window is no proof of coverage. The check runs under the day lock, before the delete, in the day's transaction. A refused day keeps its rows, is cleared from `pending` and counted settled (so the watermark never sticks behind it), is logged, listed in `collector.protected` and recorded in `cursor.clusters[<cluster>].protected` (last 30); `strict_history=True` also raises `CollectorError`. The only override is `refresh_days` plus a non-empty `refresh_reason`: the replacement is made and audited in `cursor.clusters[<cluster>].refreshes` with the guard reason and before/after coverage. Provisional days, first collections and empty responses are unchanged (empty never deletes). |
