# FOCUS columns we read

> **Contract.** Changes need a PR titled `contract: ...` authored through Claude Code, plus a
> `CHANGELOG.md` entry. Mirrored in code by `mlcost.models.FOCUS_COLUMNS`,
> `FOCUS_REQUIRED_COLUMNS` and `FOCUS_COLUMN_ALIASES`;
> `tests/contract/test_focus_columns_contract.py` fails if this file and the code disagree.

BurnRate reads a **subset** of the [FinOps Open Cost and Usage Specification](https://focus.finops.org)
(FOCUS) and stores it in `cost_line_items` (`contracts/schema.sql`) through the
`CostLineItem` model. Per-provider differences are handled only at the edge, in the
collectors (`collectors/focus_aws.py`, `collectors/focus_gcp.py`). Everything after
`collectors/focus.py` sees one schema.

## Column map

Canonical names are FOCUS 1.0 column names. Aliases are matched **case-insensitively** after
the canonical name. A renamed column in a newer FOCUS version is one alias entry here plus the
same entry in `FOCUS_COLUMN_ALIASES`.

<!-- contract-table:focus-columns -->
| FOCUS column | `CostLineItem` field | Type | Required | Aliases |
| --- | --- | --- | --- | --- |
| `BilledCost` | `billed_cost` | Money | yes | `billed_cost` |
| `EffectiveCost` | `effective_cost` | Money | yes | `effective_cost`, `AmortizedCost`, `amortized_cost` |
| `ListCost` | `list_cost` | Money | no | `list_cost` |
| `BillingCurrency` | `billing_currency` | ISO 4217 code | no | `billing_currency` |
| `ChargePeriodStart` | `charge_period_start` | UTC timestamp | yes | `charge_period_start` |
| `ChargePeriodEnd` | `charge_period_end` | UTC timestamp | yes | `charge_period_end` |
| `ChargeCategory` | `charge_category` | enum | yes | `charge_category`, `ChargeType`, `charge_type` |
| `ProviderName` | `provider` | text | yes | `provider_name`, `ServiceProviderName`, `service_provider_name` |
| `BillingAccountId` | `billing_account_id` | text | no | `billing_account_id` |
| `SubAccountId` | `sub_account_id` | text | no | `sub_account_id` |
| `ServiceName` | `service_name` | text | yes | `service_name` |
| `ServiceCategory` | `service_category` | text | no | `service_category` |
| `ResourceId` | `resource_id` | text | no | `resource_id` |
| `ResourceName` | `resource_name` | text | no | `resource_name` |
| `RegionId` | `region_id` | text | no | `region_id`, `Region`, `region` |
| `SkuId` | `sku_id` | text | no | `sku_id` |
| `ConsumedQuantity` | `consumed_quantity` | decimal (6 dp) | no | `consumed_quantity`, `UsageQuantity`, `usage_quantity` |
| `ConsumedUnit` | `consumed_unit` | text | no | `consumed_unit`, `UsageUnit`, `usage_unit` |
| `Tags` | `tags` | map of text to text | no | `tags` |
<!-- /contract-table:focus-columns -->

Where the aliases come from:

- **snake_case** forms: the same columns as written by BigQuery, Polars or warehouse exports
  that lowercase names.
- `AmortizedCost`, `ChargeType`, `Region`, `UsageQuantity`, `UsageUnit`: pre-1.0 FOCUS
  names, before the 1.0 release renamed them.
- `ServiceProviderName`: the name newer FOCUS releases use in place of `ProviderName`.

The pre-1.0 and post-1.0 aliases come from the published specification history. Task 2.2
must check them against a real AWS Data Exports FOCUS file and fix any mismatch through a
`contract:` PR, never in the collector alone.

Two `CostLineItem` fields do not come from FOCUS:

| Field | Set by |
| --- | --- |
| `source` | the collector: `aws_focus`, `gcp_billing` or `synthetic` |
| `row_hash` | the normaliser: lowercase hex SHA-256 of the canonical JSON of the source row (keys sorted, values as strings), so re-ingesting the same file is a no-op |

## Normalisation rules

1. **Money** (`BilledCost`, `EffectiveCost`, `ListCost`) is parsed from its string form into
   `Decimal`. Never parse money through a binary float or do float arithmetic on it. If the
   source carries more than 6 decimal places, round once with `mlcost.models.to_money`
   (`ROUND_HALF_EVEN`).
2. **Timestamps** must carry a time zone or be documented as UTC by the provider. They are
   converted to UTC. FOCUS `ChargePeriodEnd` is exclusive.
3. **`ChargeCategory`** must be one of `Usage`, `Purchase`, `Tax`, `Credit`, `Adjustment`
   (`mlcost.models.ChargeCategory`). Map the pre-1.0 `ChargeType` values onto these.
4. **`BillingCurrency`** defaults to `USD` when absent. Non-USD rows are stored as they are.
   The v0.1 engine allocates USD only and fails a day that contains non-USD rows instead of
   guessing an exchange rate (see `contracts/metrics.md`, conservation).
5. **`Tags`** may arrive as a JSON string, a Parquet map or a struct. Every form becomes
   `dict[str, str]`. Keys are lowercased and a leading `user:` (AWS user-defined tags) is
   stripped, so `user:ml-model` becomes `ml-model`. `CostLineItem` rejects keys that are not
   normalised.
6. A row missing any **required** column (`BilledCost`, `EffectiveCost`,
   `ChargePeriodStart`, `ChargePeriodEnd`, `ChargeCategory`, `ProviderName`, `ServiceName`)
   goes to the dead-letter list returned by `normalise_focus_frame`, with a reason. It is
   never dropped silently and never written.

## Which cost column the engine uses

`engine.use_effective_cost: true` (the default) allocates `effective_cost`, which includes
discounts and amortised commitments. `false` allocates `billed_cost`. The engine reads one
column for the whole run and never mixes the two.

## Node rows

A billing row is a **node row** when its `resource_id` equals the `provider_id` of a node in
`k8s_allocations` for the same UTC day. Node rows feed reconciliation and are not allocated
directly, so the same money is never counted twice (see `contracts/metrics.md`). On kind, the
synthetic generator writes `resource_id = kind://<node-name>` so the same path is tested
locally.

The match is plain string equality, so both sides must use the **node providerID form**
(`spec.providerID`, which OpenCost reports): the collectors normalise to it, the engine never
guesses.

| Provider | Node `provider_id` (from OpenCost) | Billing `resource_id` must be normalised to |
| --- | --- | --- |
| kind (synthetic) | `kind://<node>` | `kind://<node>` (written by the generator) |
| AWS | `aws:///<az>/<instance-id>` | the same, built from the FOCUS resource ID and availability zone (task 2.2, verified against a real export) |
| GCP | `gce://<project>/<zone>/<instance-name>` | the same, built from the **detailed** export's resource columns (task 2.2) |

A billing row that cannot be normalised keeps its raw `resource_id`; it then matches no node
and is allocated as an ordinary cloud row by tag.

## GCP billing export (not FOCUS-native)

`collectors/focus_gcp.py` (task 2.2) maps the GCP billing export table onto the same fields.
This is guidance for that task; check the exact names against the live table schema.

**Only the detailed (resource-level) export is supported when GKE clusters are tracked.**
Google's *standard* usage cost export has no resource-level columns, so its Compute Engine
rows for cluster nodes cannot be recognised as node rows. They would then be allocated as
untagged cloud cost while OpenCost's estimate for the same nodes is also counted: double
counting, whether reconciliation is on or off. The collector therefore checks the table for
the `resource` columns and fails with a clear message when they are missing. The table below names the detailed-export columns.

| GCP export column | `CostLineItem` field |
| --- | --- |
| `usage_start_time` | `charge_period_start` |
| `usage_end_time` | `charge_period_end` |
| `cost` | `billed_cost` |
| `cost` + `SUM(credits.amount)` | `effective_cost` (credits are negative) |
| `currency` | `billing_currency` |
| `cost_type` (`regular`, `tax`, `adjustment`, `rounding_error`) | `charge_category` (`Usage`, `Tax`, `Adjustment`, `Adjustment`) |
| constant `Google Cloud` | `provider` |
| `billing_account_id` | `billing_account_id` |
| `project.id` | `sub_account_id` |
| `service.description` | `service_name` |
| `sku.id` | `sku_id` |
| `resource.global_name` (when present) | `resource_id` |
| `location.region` | `region_id` |
| `usage.amount` | `consumed_quantity` |
| `usage.unit` | `consumed_unit` |
| `labels` (array of `{key, value}`) | `tags` |
