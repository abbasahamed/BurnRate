-- ============================================================================
-- contracts/schema.sql  --  BurnRate database contract (PostgreSQL 17)
-- ============================================================================
--
-- CONTRACT. Changes need a PR titled "contract: ..." authored through Claude Code, plus a
-- CHANGELOG.md entry. Mirrored by src/mlcost/models.py; tests/contract/ fails on drift.
--
-- Rules every statement in this file follows:
--   * Money is NUMERIC(18,6) in USD (budgets: NUMERIC(18,2)). Never REAL / DOUBLE PRECISION.
--   * Every timestamp is TIMESTAMPTZ. Every DATE is a UTC calendar day. The migration runner
--     (mlcost.db) pins the session TimeZone to UTC; views also compute "today" in UTC.
--   * Idempotent: the whole file is applied on every migration, inside one transaction and
--     under an advisory lock. Use CREATE ... IF NOT EXISTS, CREATE OR REPLACE VIEW, and for
--     later evolutions ALTER TABLE ... ADD COLUMN IF NOT EXISTS. Never DROP in this file.
--   * Enumerated TEXT columns carry named CHECK constraints "<table>_<column>_chk" whose
--     values must equal the matching Python enum in models.py (enforced by contract tests).
--   * The name "run_id" always means an MLflow run. The engine's run is "engine_run_id".
-- ============================================================================


-- ----------------------------------------------------------------------------
-- Migration bookkeeping (written by mlcost.db.migrate)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_meta (
    singleton         BOOLEAN PRIMARY KEY DEFAULT TRUE,
    schema_sha256     TEXT NOT NULL,
    mlcost_version    TEXT NOT NULL,
    applied_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT schema_meta_singleton_chk CHECK (singleton)
);


-- ----------------------------------------------------------------------------
-- Ingestion watermarks: one row per source
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingest_watermarks (
    source            TEXT PRIMARY KEY,
    last_success_at   TIMESTAMPTZ NOT NULL,
    cursor            JSONB NOT NULL DEFAULT '{}',   -- source-specific (file keys + ETags seen, last usage_start_time, ...)
    CONSTRAINT ingest_watermarks_source_chk
        CHECK (source IN ('opencost', 'aws_focus', 'gcp_billing', 'synthetic', 'mlflow', 'prom_usage'))
);


-- ----------------------------------------------------------------------------
-- Kubernetes cost per pod per UTC day, straight from OpenCost /allocation
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS k8s_allocations (
    day               DATE NOT NULL,
    cluster           TEXT NOT NULL,
    namespace         TEXT NOT NULL,
    pod               TEXT NOT NULL,                 -- '__idle__' for OpenCost idle rows
    node              TEXT NOT NULL DEFAULT '',      -- part of the key: one idle row per node ('' if unknown)
    provider_id       TEXT,                          -- node providerID; joins cost_line_items.resource_id
    controller_kind   TEXT,
    controller        TEXT,
    labels            JSONB NOT NULL DEFAULT '{}',   -- canonical hyphenated keys (contracts/labels.md)
    cpu_core_hours    NUMERIC(18,6) NOT NULL DEFAULT 0,
    gpu_hours         NUMERIC(18,6) NOT NULL DEFAULT 0,
    ram_byte_hours    NUMERIC(24,2) NOT NULL DEFAULT 0,
    cpu_cost          NUMERIC(18,6) NOT NULL DEFAULT 0,
    gpu_cost          NUMERIC(18,6) NOT NULL DEFAULT 0,
    ram_cost          NUMERIC(18,6) NOT NULL DEFAULT 0,
    pv_cost           NUMERIC(18,6) NOT NULL DEFAULT 0,
    network_cost      NUMERIC(18,6) NOT NULL DEFAULT 0,
    lb_cost           NUMERIC(18,6) NOT NULL DEFAULT 0,
    total_cost        NUMERIC(18,6) NOT NULL DEFAULT 0,  -- OpenCost's own total, kept for audit only
    provisional       BOOLEAN NOT NULL DEFAULT FALSE,    -- TRUE while the UTC day is still in progress
    ingested_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, cluster, namespace, pod, node)
);
CREATE INDEX IF NOT EXISTS k8s_allocations_day_provider_idx
    ON k8s_allocations (day, provider_id);


-- ----------------------------------------------------------------------------
-- Cloud billing line items, normalised to a FOCUS subset (contracts/focus_columns.md)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cost_line_items (
    id                    BIGSERIAL PRIMARY KEY,
    source                TEXT NOT NULL,
    charge_period_start   TIMESTAMPTZ NOT NULL,
    charge_period_end     TIMESTAMPTZ NOT NULL,
    charge_category       TEXT NOT NULL,
    billed_cost           NUMERIC(18,6) NOT NULL,
    effective_cost        NUMERIC(18,6) NOT NULL,     -- after discounts and amortised commitments
    list_cost             NUMERIC(18,6),
    billing_currency      TEXT NOT NULL DEFAULT 'USD', -- ISO 4217; the v0.1 engine allocates USD only
    provider              TEXT NOT NULL,              -- 'AWS' | 'Google Cloud' | 'Synthetic' | ...
    billing_account_id    TEXT,
    sub_account_id        TEXT,                       -- AWS account / GCP project
    service_name          TEXT NOT NULL,
    service_category      TEXT,                       -- FOCUS ServiceCategory: 'Compute' | 'Storage' | ...
    resource_id           TEXT,                       -- for EC2/GCE nodes this equals the node providerID
    resource_name         TEXT,
    region_id             TEXT,
    sku_id                TEXT,
    consumed_quantity     NUMERIC(24,6),
    consumed_unit         TEXT,
    tags                  JSONB NOT NULL DEFAULT '{}', -- keys lowercased, 'user:' prefix stripped
    row_hash              TEXT NOT NULL,              -- sha256 hex of the canonical source row
    ingested_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT cost_line_items_source_row_hash_key UNIQUE (source, row_hash),
    CONSTRAINT cost_line_items_source_chk
        CHECK (source IN ('aws_focus', 'gcp_billing', 'synthetic')),
    CONSTRAINT cost_line_items_charge_category_chk
        CHECK (charge_category IN ('Usage', 'Purchase', 'Tax', 'Credit', 'Adjustment')),
    CONSTRAINT cost_line_items_billing_currency_chk
        CHECK (billing_currency ~ '^[A-Z]{3}$'),
    CONSTRAINT cost_line_items_period_chk
        CHECK (charge_period_end > charge_period_start),  -- end is exclusive; zero length has no day
    CONSTRAINT cost_line_items_row_hash_chk
        CHECK (row_hash ~ '^[0-9a-f]{64}$')
);
-- UTC calendar day of the charge. "timestamptz::date" depends on the session TimeZone and is
-- not IMMUTABLE, so it cannot be indexed; "AT TIME ZONE 'UTC'" pins it.
CREATE INDEX IF NOT EXISTS cost_line_items_utc_day_idx
    ON cost_line_items (((charge_period_start AT TIME ZONE 'UTC')::date));
CREATE INDEX IF NOT EXISTS cost_line_items_period_idx
    ON cost_line_items (charge_period_start, charge_period_end);
CREATE INDEX IF NOT EXISTS cost_line_items_resource_idx
    ON cost_line_items (resource_id);
CREATE INDEX IF NOT EXISTS cost_line_items_tags_idx
    ON cost_line_items USING GIN (tags);


-- ----------------------------------------------------------------------------
-- MLflow run metadata
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ml_runs (
    run_id            TEXT PRIMARY KEY,               -- MLflow run ID
    experiment_id     TEXT NOT NULL,
    experiment_name   TEXT NOT NULL,                  -- joins allocated_costs.experiment
    model             TEXT,                           -- run tag ml-model (NULL when absent)
    team              TEXT,                           -- run tag ml-team
    status            TEXT,                           -- MLflow status: RUNNING | FINISHED | FAILED | KILLED | SCHEDULED
    start_time        TIMESTAMPTZ,
    end_time          TIMESTAMPTZ,
    metrics           JSONB NOT NULL DEFAULT '{}',    -- latest value of each metric (not money)
    params            JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ml_runs_experiment_name_idx ON ml_runs (experiment_name);
CREATE INDEX IF NOT EXISTS ml_runs_model_idx ON ml_runs (model);


-- ----------------------------------------------------------------------------
-- Prometheus request counts per model per UTC day (unit economics)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS model_usage (
    day               DATE NOT NULL,
    model             TEXT NOT NULL,
    requests          BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (day, model),
    CONSTRAINT model_usage_requests_chk CHECK (requests >= 0)
);


-- ----------------------------------------------------------------------------
-- Engine runs (one row per "mlcost run" allocation pass)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS engine_runs (
    engine_run_id         BIGSERIAL PRIMARY KEY,
    started_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at           TIMESTAMPTZ,
    days                  DATE[] NOT NULL,
    status                TEXT NOT NULL,
    total_billed_usd      NUMERIC(18,6),             -- conservation input, summed over days
    total_allocated_usd   NUMERIC(18,6),             -- conservation output, summed over days
    max_day_drift_usd     NUMERIC(18,6),             -- largest |output - input| of any day
    message               TEXT,
    CONSTRAINT engine_runs_status_chk CHECK (status IN ('running', 'ok', 'failed'))
);


-- ----------------------------------------------------------------------------
-- OUTPUT: the one fact table everything reads
-- ----------------------------------------------------------------------------
-- Row kinds (also enforced in models.AllocatedCost):
--   direct       model = <label>,            method = 'direct',                       reason = ''
--   spread       model = <label>,            method IN ('proportional','even'),
--                cost_type = 'shared',       experiment = '',                         reason = ''
--   shared kept  model = '__shared__',       method = 'none'
--   unallocated  model = '__unallocated__',  method = 'none',                         reason <> ''
-- Conservation, per day:  SUM(amount_usd) = conservation input (contracts/metrics.md).
CREATE TABLE IF NOT EXISTS allocated_costs (
    day               DATE NOT NULL,
    model             TEXT NOT NULL,
    experiment        TEXT NOT NULL DEFAULT '',
    team              TEXT NOT NULL DEFAULT '',
    stage             TEXT NOT NULL DEFAULT '',
    env               TEXT NOT NULL DEFAULT '',
    cost_type         TEXT NOT NULL,
    source            TEXT NOT NULL,
    method            TEXT NOT NULL,
    reason            TEXT NOT NULL DEFAULT '',
    amount_usd        NUMERIC(18,6) NOT NULL,        -- may be negative (credits)
    engine_run_id     BIGINT NOT NULL REFERENCES engine_runs (engine_run_id),
    PRIMARY KEY (day, model, experiment, team, stage, env, cost_type, source, method, reason),
    CONSTRAINT allocated_costs_model_chk
        CHECK (model IN ('__shared__', '__unallocated__')
               OR model ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
    CONSTRAINT allocated_costs_experiment_chk
        CHECK (experiment = '' OR experiment ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
    CONSTRAINT allocated_costs_team_chk
        CHECK (team = '' OR team ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
    CONSTRAINT allocated_costs_stage_chk
        CHECK (stage IN ('', 'train', 'serve', 'eval', 'data-prep', 'notebook')),
    CONSTRAINT allocated_costs_env_chk
        CHECK (env IN ('', 'dev', 'staging', 'prod')),
    CONSTRAINT allocated_costs_cost_type_chk
        CHECK (cost_type IN ('compute_cpu', 'compute_gpu', 'memory', 'storage', 'network',
                             'managed_service', 'shared', 'other')),
    CONSTRAINT allocated_costs_source_chk
        CHECK (source IN ('opencost', 'aws_focus', 'gcp_billing', 'synthetic')),
    CONSTRAINT allocated_costs_method_chk
        CHECK (method IN ('direct', 'proportional', 'even', 'none')),
    CONSTRAINT allocated_costs_row_kind_chk
        CHECK (
            CASE
                WHEN model = '__unallocated__' THEN method = 'none' AND reason <> ''
                WHEN model = '__shared__'      THEN method = 'none'
                WHEN method = 'direct'         THEN reason = ''
                WHEN method IN ('proportional', 'even')
                                               THEN cost_type = 'shared' AND experiment = '' AND reason = ''
                ELSE FALSE                     -- a real model can never have method 'none'
            END
        )
);
CREATE INDEX IF NOT EXISTS allocated_costs_model_day_idx ON allocated_costs (model, day);
CREATE INDEX IF NOT EXISTS allocated_costs_team_day_idx ON allocated_costs (team, day);
CREATE INDEX IF NOT EXISTS allocated_costs_experiment_idx
    ON allocated_costs (experiment) WHERE experiment <> '';


-- ----------------------------------------------------------------------------
-- Unallocated offenders: who caused each __unallocated__ dollar
-- ----------------------------------------------------------------------------
-- A drill-down of the __unallocated__ rows of allocated_costs, written by the engine in the
-- same transaction. For every (day, reason, source):
--   SUM(unallocated_details.amount_usd) = SUM(allocated_costs.amount_usd WHERE model='__unallocated__')
-- Never add these rows to allocated_costs totals: they are the same money, itemised.
CREATE TABLE IF NOT EXISTS unallocated_details (
    day               DATE NOT NULL,
    reason            TEXT NOT NULL,
    source            TEXT NOT NULL,
    namespace         TEXT NOT NULL DEFAULT '',       -- Kubernetes namespace ('' for cloud rows)
    resource          TEXT NOT NULL DEFAULT '',       -- controller (else pod) name, or cloud resource_id / service
    amount_usd        NUMERIC(18,6) NOT NULL,
    engine_run_id     BIGINT NOT NULL REFERENCES engine_runs (engine_run_id),
    PRIMARY KEY (day, reason, source, namespace, resource),
    CONSTRAINT unallocated_details_reason_chk CHECK (reason <> ''),
    CONSTRAINT unallocated_details_source_chk
        CHECK (source IN ('opencost', 'aws_focus', 'gcp_billing', 'synthetic'))
);


-- ----------------------------------------------------------------------------
-- Budgets (synced from budgets.yaml)
-- ----------------------------------------------------------------------------
-- Sorting and de-duplicating thresholds is canonicalisation done by mlcost.models.Budget before
-- sync (task 3.4); the CHECKs reject only what that model could never represent.
CREATE TABLE IF NOT EXISTS budgets (
    id                TEXT PRIMARY KEY,
    scope_type        TEXT NOT NULL,
    scope_value       TEXT NOT NULL,
    period            TEXT NOT NULL DEFAULT 'monthly',
    amount_usd        NUMERIC(18,2) NOT NULL,
    thresholds        INT[] NOT NULL DEFAULT '{50,80,100}',
    channels          TEXT[] NOT NULL DEFAULT '{}',
    CONSTRAINT budgets_id_chk CHECK (id ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
    CONSTRAINT budgets_scope_value_chk
        CHECK (scope_type = 'total' OR scope_value ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
    CONSTRAINT budgets_scope_type_chk
        CHECK (scope_type IN ('model', 'team', 'experiment', 'total')),
    CONSTRAINT budgets_period_chk CHECK (period IN ('monthly')),
    CONSTRAINT budgets_amount_chk CHECK (amount_usd > 0),
    CONSTRAINT budgets_total_scope_chk CHECK (scope_type <> 'total' OR scope_value = 'all'),
    CONSTRAINT budgets_thresholds_chk
        CHECK (cardinality(thresholds) > 0 AND array_position(thresholds, NULL) IS NULL
               AND 1 <= ALL (thresholds) AND 1000 >= ALL (thresholds)),
    CONSTRAINT budgets_channels_chk
        CHECK (channels <@ ARRAY['discord', 'slack', 'email']::TEXT[])
);


-- ============================================================================
-- FUNCTIONS
-- ============================================================================

-- Exact banker's rounding of numerator / denominator to `places` decimals, identical to
-- Python Decimal ROUND_HALF_EVEN on the exact quotient. Money derived in SQL must use this:
-- PostgreSQL's ROUND(numeric) rounds ties away from zero, and a plain "/" already rounds the
-- quotient to a limited scale, so rounding that result again can be off by one unit.
-- Method: scale the numerator by 10^places (exact NUMERIC multiplication, never BIGINT), take
-- the exact truncated quotient q = div(n, d) and remainder r = mod(n, d), then move q one unit
-- away from zero when 2|r| > |d|, or when 2|r| = |d| (an exact tie) and q is odd. Signs are
-- symmetric; a zero denominator raises division_by_zero.
CREATE OR REPLACE FUNCTION mlcost_div_round_half_even(
    numerator NUMERIC, denominator NUMERIC, places INTEGER
)
RETURNS NUMERIC
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$
    SELECT (q + CASE
                    WHEN 2 * abs(r) > abs(denominator)
                      OR (2 * abs(r) = abs(denominator) AND mod(q, 2) <> 0)
                        THEN sign(numerator) * sign(denominator)
                    ELSE 0
                END) * ('1e-' || places)::NUMERIC
    FROM (
        SELECT div(n, denominator) AS q, mod(n, denominator) AS r
        FROM (SELECT numerator * ('1e' || places)::NUMERIC AS n) AS scaled
    ) AS parts
$$;

-- Banker's rounding of one value, identical to mlcost.models.to_money.
CREATE OR REPLACE FUNCTION mlcost_round_half_even(value NUMERIC, places INTEGER)
RETURNS NUMERIC
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$
    SELECT mlcost_div_round_half_even(value, 1, places)
$$;


-- ============================================================================
-- VIEWS (read by Grafana, the API and the exporter). "Today" is always the UTC date.
-- ============================================================================

-- Daily cost per model, with the dimensions dashboards filter on.
CREATE OR REPLACE VIEW v_daily_by_model AS
SELECT
    day,
    model,
    team,
    stage,
    env,
    cost_type,
    SUM(amount_usd) AS amount_usd
FROM allocated_costs
GROUP BY day, model, team, stage, env, cost_type;


-- Month-to-date (UTC calendar month) cost per model.
CREATE OR REPLACE VIEW v_mtd_by_model AS
WITH bounds AS (
    SELECT
        date_trunc('month', now() AT TIME ZONE 'UTC')::date AS month_start,
        (now() AT TIME ZONE 'UTC')::date                    AS today
)
SELECT
    b.month_start,
    ac.model,
    ac.team,
    SUM(ac.amount_usd)                                                         AS amount_usd,
    COALESCE(SUM(ac.amount_usd) FILTER (WHERE ac.method = 'direct'), 0)         AS direct_usd,
    COALESCE(SUM(ac.amount_usd) FILTER (WHERE ac.method IN ('proportional', 'even')), 0)
                                                                               AS shared_usd,
    MAX(ac.day)                                                                AS last_day
FROM allocated_costs AS ac
CROSS JOIN bounds AS b
WHERE ac.day >= b.month_start
  AND ac.day <= b.today
GROUP BY b.month_start, ac.model, ac.team;


-- Cost per experiment joined with MLflow runs. Runs are matched by experiment name AND model
-- (ml-experiment label = MLflow experiment name, run tag ml-model = model; contracts/labels.md),
-- so two models sharing an experiment name never see each other's runs. Runs without an
-- ml-model tag are not attributed. Metrics come from the model's latest run of the experiment.
-- Cost per metric point needs a configured metric and baseline, so the API computes it.
CREATE OR REPLACE VIEW v_experiment_cost AS
WITH cost AS (
    SELECT
        model,
        experiment,
        team,
        SUM(amount_usd) AS cost_usd,
        MIN(day)        AS first_day,
        MAX(day)        AS last_day
    FROM allocated_costs
    WHERE experiment <> ''
    GROUP BY model, experiment, team
),
run_stats AS (
    SELECT
        experiment_name,
        model,
        COUNT(*)        AS run_count,
        MIN(start_time) AS first_start_time,
        MAX(end_time)   AS last_end_time
    FROM ml_runs
    WHERE model IS NOT NULL
    GROUP BY experiment_name, model
),
latest_run AS (
    SELECT DISTINCT ON (experiment_name, model)
        experiment_name,
        model,
        run_id  AS latest_run_id,
        status  AS latest_run_status,
        metrics AS latest_metrics
    FROM ml_runs
    WHERE model IS NOT NULL
    ORDER BY experiment_name, model, end_time DESC NULLS LAST, start_time DESC NULLS LAST, run_id
)
SELECT
    c.model,
    c.experiment,
    c.team,
    c.cost_usd,
    c.first_day,
    c.last_day,
    COALESCE(rs.run_count, 0)                                        AS run_count,
    rs.first_start_time,
    rs.last_end_time,
    EXTRACT(EPOCH FROM (rs.last_end_time - rs.first_start_time))     AS duration_seconds,
    lr.latest_run_id,
    lr.latest_run_status,
    COALESCE(lr.latest_metrics, '{}'::jsonb)                         AS latest_metrics
FROM cost AS c
LEFT JOIN run_stats  AS rs ON rs.experiment_name = c.experiment AND rs.model = c.model
LEFT JOIN latest_run AS lr ON lr.experiment_name = c.experiment AND lr.model = c.model;


-- Serving cost per 1,000 requests per model per day. Serve cost includes shared cost spread
-- onto the model's serve stage. NULL when requests < 100 (too few to be meaningful).
CREATE OR REPLACE VIEW v_cost_per_1k_requests AS
WITH serve AS (
    SELECT day, model, SUM(amount_usd) AS serve_cost_usd
    FROM allocated_costs
    WHERE stage = 'serve'
    GROUP BY day, model
)
SELECT
    s.day,
    s.model,
    s.serve_cost_usd,
    u.requests,
    CASE
        WHEN u.requests >= 100
            THEN mlcost_div_round_half_even(s.serve_cost_usd * 1000, u.requests, 6)
    END AS cost_per_1k_requests_usd
FROM serve AS s
JOIN model_usage AS u ON u.day = s.day AND u.model = s.model;


-- Budget spend for the current UTC month. Scope semantics:
--   total      -> every allocated_costs row (direct + shared + unallocated)
--   model      -> rows where model = scope_value (direct + spread shared)
--   team       -> rows where team = scope_value (direct + spread shared)
--   experiment -> rows where experiment = scope_value (direct only; spread rows have experiment '')
-- The forecast is computed in Python (mlcost.budgets.forecast), not here.
CREATE OR REPLACE VIEW v_budget_status AS
WITH bounds AS (
    SELECT
        date_trunc('month', now() AT TIME ZONE 'UTC')::date AS period_start,
        (date_trunc('month', now() AT TIME ZONE 'UTC') + INTERVAL '1 month - 1 day')::date
                                                            AS period_end,
        (now() AT TIME ZONE 'UTC')::date                    AS today
),
spend AS (
    SELECT
        bu.id,
        COALESCE(SUM(ac.amount_usd), 0) AS spent_usd
    FROM budgets AS bu
    CROSS JOIN bounds AS b
    LEFT JOIN allocated_costs AS ac
        ON ac.day >= b.period_start
       AND ac.day <= b.today
       AND (
               bu.scope_type = 'total'
            OR (bu.scope_type = 'model'      AND ac.model      = bu.scope_value)
            OR (bu.scope_type = 'team'       AND ac.team       = bu.scope_value)
            OR (bu.scope_type = 'experiment' AND ac.experiment = bu.scope_value)
       )
    GROUP BY bu.id
)
SELECT
    bu.id            AS budget_id,
    bu.scope_type,
    bu.scope_value,
    bu.period,
    bu.amount_usd,
    bu.thresholds,
    bu.channels,
    b.period_start,
    b.period_end,
    s.spent_usd,
    ROUND(s.spent_usd * 100 / bu.amount_usd, 2) AS pct_spent,
    ARRAY(
        SELECT t
        FROM unnest(bu.thresholds) AS t
        WHERE s.spent_usd * 100 >= bu.amount_usd * t
        ORDER BY t
    )                AS breached_thresholds
FROM budgets AS bu
CROSS JOIN bounds AS b
JOIN spend AS s ON s.id = bu.id;


-- Share of each day's cost that could not be attributed.
CREATE OR REPLACE VIEW v_unallocated_share AS
SELECT
    day,
    SUM(amount_usd)                                                          AS total_usd,
    COALESCE(SUM(amount_usd) FILTER (WHERE model = '__unallocated__'), 0)    AS unallocated_usd,
    COALESCE(SUM(amount_usd) FILTER (WHERE model = '__shared__'), 0)         AS shared_usd,
    CASE
        WHEN SUM(amount_usd) <> 0 THEN
            ROUND(COALESCE(SUM(amount_usd) FILTER (WHERE model = '__unallocated__'), 0)
                  / SUM(amount_usd), 6)
    END                                                                      AS unallocated_ratio
FROM allocated_costs
GROUP BY day;
