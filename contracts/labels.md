# Label taxonomy

> **Contract.** Changes need a PR titled `contract: ...` authored through Claude Code, plus a
> `CHANGELOG.md` entry. Mirrored in code by `mlcost.models.LABEL_KEYS`, `REQUIRED_LABEL_KEYS`,
> `STAGES`, `ENVS` and `LABEL_VALUE_PATTERN`; `tests/contract/test_labels_contract.py` fails if
> this file and the code disagree.

BurnRate attributes cost by four required labels and two optional ones. The **same keys** are
used on Kubernetes workloads, AWS resource tags and GCP resource labels. That shared key set is
the join between OpenCost pod costs, FOCUS billing rows and MLflow runs.

## Keys

<!-- contract-table:labels -->
| Key | Required | Required on | Allowed values | Example |
| --- | --- | --- | --- | --- |
| `ml-model` | yes | every ML Job, CronJob, Deployment, StatefulSet; cloud resources used by a model | label value pattern | `churn-predictor` |
| `ml-experiment` | when `ml-stage` is `train` or `eval` | training and eval Jobs | label value pattern | `churn-xgb-v3` |
| `ml-team` | yes | everything with `ml-model` | label value pattern | `growth` |
| `ml-stage` | yes | everything with `ml-model` | `train`, `serve`, `eval`, `data-prep`, `notebook` | `train` |
| `ml-run-id` | no | training Jobs | MLflow run ID (opaque string) | `9f2c4e1a0b7d4c3e8f6a5b4c3d2e1f0a` |
| `ml-env` | no | anything | `dev`, `staging`, `prod` | `dev` |
<!-- /contract-table:labels -->

## Value rules

Label value pattern (applies to `ml-model`, `ml-experiment`, `ml-team`):

<!-- contract-value:label-value-pattern -->
```
^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$
```
<!-- /contract-value:label-value-pattern -->

- Lowercase letters, digits and `-` only. 1 to 63 characters. It must start and end with a
  letter or digit. This is the intersection of Kubernetes label-value rules, AWS tag rules and
  GCP label rules, so one value works everywhere.
- `ml-stage` must be one of the stage values listed above.
- `ml-env` must be one of `dev`, `staging`, `prod`.
- `ml-run-id` is an opaque MLflow run ID and is not pattern-checked (MLflow IDs are 32 hex
  characters, but other trackers may differ).
- The reserved model names `__shared__` and `__unallocated__` can never be valid label values
  (they contain `_`), so a workload cannot claim to be one of them.

## Where labels come from

| Source | Where the keys appear | Normalisation done by BurnRate |
| --- | --- | --- |
| Kubernetes (OpenCost `/allocation`) | `properties.labels` of each allocation | OpenCost and Prometheus may sanitise `ml-model` to `ml_model` or `label_ml_model`. The OpenCost collector maps these back to the hyphenated key. |
| AWS FOCUS export | `Tags` column; user tags carry a `user:` prefix (`user:ml-model`) | The FOCUS normaliser strips the leading `user:` and lowercases keys. |
| GCP billing export | `labels` (array of `{key, value}`) | Converted to a `dict[str, str]`; GCP keys are already lowercase. |
| MLflow | run tags `ml-model`, `ml-team`, `ml-experiment` | Read as-is. |

After normalisation every stored key is the canonical hyphenated form shown in the table.
`cost_line_items.tags` never contains a `user:` prefix or an uppercase key.

## How each label is used

- `ml-model` decides **direct allocation**. A Kubernetes pod or cloud resource without it is
  `__unallocated__` (reason `missing_label` for pods, `untagged_cloud_resource` for cloud
  rows), unless it is idle or system cost, which goes to the shared pool.
- An `ml-model` value that breaks the value pattern is treated as missing, with reason
  `invalid_label`, so a typo never creates a phantom model.
- `ml-experiment` links cost to an MLflow experiment **by name and model**: a run counts for
  an experiment's cost only when its MLflow experiment name equals the `ml-experiment` value
  **and** its `ml-model` run tag equals the cost's model. Every MLflow run must therefore set
  the `ml-model` tag; runs without it are not attributed. Two models may reuse an experiment
  name without mixing their runs, but keeping experiment names unique across models is still
  recommended for readability. If `ml-experiment` is missing but `ml-run-id` matches an
  MLflow run, the engine fills the experiment from that run.
- `ml-team`, `ml-stage` and `ml-env` are copied to `allocated_costs`. An invalid `ml-stage`
  or `ml-env` value is stored as an empty string, never rejected, so one bad label cannot
  fail an engine run.

## Prometheus and dashboards

- kube-state-metrics exposes these keys as `label_ml_model`, `label_ml_experiment` and so on.
- BurnRate's own exporter uses the short label names `model`, `experiment`, `team`, `stage`,
  `env` (see `contracts/metrics.md`). Dashboards use the exporter's labels.

## Enforcement

The Kyverno policy (`deploy/policies/kyverno/require-ml-labels.yaml`, task 1.3) must use
**exactly** the pattern and stage list above. It enforces them in `ml-train` and `ml-serve`
and audits `ml-sandbox`.
