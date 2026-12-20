# Labelling ML workloads for BurnRate

BurnRate attributes every dollar to a model through a small set of labels. The same keys are
used on Kubernetes workloads, AWS tags and GCP labels, so one value joins pod costs, cloud
billing rows and MLflow runs. The rules below come from
[`contracts/labels.md`](../contracts/labels.md), which is the source of truth.

## The labels

| Key | Required | Values | Example |
| --- | --- | --- | --- |
| `ml-model` | yes | label value pattern | `churn-predictor` |
| `ml-team` | yes | label value pattern | `growth` |
| `ml-stage` | yes | `train`, `serve`, `eval`, `data-prep`, `notebook` | `train` |
| `ml-experiment` | when `ml-stage` is `train` or `eval` | label value pattern | `churn-xgb-v3` |
| `ml-run-id` | no | MLflow run ID (not checked) | `9f2c4e1a0b7d4c3e8f6a5b4c3d2e1f0a` |
| `ml-env` | no | `dev`, `staging`, `prod` | `dev` |

**Label value pattern:** `^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`. In words:

- use only lowercase letters, digits and `-`
- use 1 to 63 characters
- start and end with a letter or digit

This is the intersection of the Kubernetes, AWS and GCP rules, so one value works everywhere.

| Valid | Invalid | Why it is invalid |
| --- | --- | --- |
| `churn-predictor` | `Churn-Predictor` | uppercase |
| `reco-ranker` | `reco_ranker` | underscore |
| `a` | `-churn`, `churn-` | starts or ends with `-` |
| 63 characters | 64 characters | too long |

The keys are exact. `ML_MODEL`, `ml_model` and `Ml-Model` are different keys, and BurnRate
ignores them.

## What is enforced where

| Namespace | Policy | Effect |
| --- | --- | --- |
| `ml-train`, `ml-serve` | `require-ml-labels.yaml`, Enforce | Pods, Jobs, CronJobs, Deployments and StatefulSets that break the rules are **rejected** |
| `ml-sandbox` | `audit-sandbox-label-style.yaml`, Audit | nothing is blocked; cloud-style keys and invalid values are reported |
| anything else | none | not checked |

Labels go on the **Pod template** (`spec.template.metadata.labels`, or
`spec.jobTemplate.spec.template.metadata.labels` for a CronJob). OpenCost reads Pod labels;
labels only on the controller's own `metadata` are not used for cost. Kyverno checks the
template, so a bad workload is rejected when you apply it, not later when its Pods fail to
start.

A template with no `metadata` block at all, or with no `labels`, is treated as having no
labels: in `ml-train` and `ml-serve` it is denied for the missing labels, and in `ml-sandbox`
it is admitted. The policies read labels with `has()` checks instead of `?.` because Kyverno's
autogen rewrites `object.metadata` to the template path; `object.?metadata` would escape that
rewrite and check the controller's own labels instead.

A rejection names the label to fix. For the training Job below without `ml-model`, the
Kyverno CLI prints:

```text
policy require-ml-model -> resource ml-train/Job/churn-train failed:
1 - validation add label ml-model (the model this workload costs money for, for example ml-model: churn-predictor). See https://github.com/abbasahamed/BurnRate/blob/main/docs/labels.md
```

In the cluster, `kubectl apply` reports the same text from the admission webhook:

```text
Error from server: admission webhook "vpol.validate.kyverno.svc-fail-finegrained-require-ml-model"
denied the request: Policy require-ml-model failed: add label ml-model (...). See .../docs/labels.md
```

Each label has its own policy. When several labels are wrong, `kubectl` shows one of the
failing policies at a time, so fix it and apply again (or run the Kyverno CLI check below to
see them all at once).

## Kubernetes examples

These examples are checked against the policies with the Kyverno CLI (see "Checking your
labels" below).

### Training Job

Training needs `ml-experiment`, the MLflow experiment name. Add `ml-run-id` when the run ID is
known before the Pod starts.

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: churn-train
  namespace: ml-train
spec:
  backoffLimit: 0
  template:
    metadata:
      labels:
        ml-model: churn-predictor
        ml-team: growth
        ml-stage: train
        ml-experiment: churn-xgb-v3
        ml-env: dev
    spec:
      restartPolicy: Never
      containers:
        - name: train
          image: python:3.12-slim
          command: ["python", "-c", "print('training churn-predictor')"]
          resources:
            requests: {cpu: 500m, memory: 512Mi}
```

### CronJob

A nightly feature build. `data-prep` does not need `ml-experiment`.

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: churn-features-nightly
  namespace: ml-train
spec:
  schedule: "0 2 * * *"
  jobTemplate:
    spec:
      template:
        metadata:
          labels:
            ml-model: churn-predictor
            ml-team: growth
            ml-stage: data-prep
        spec:
          restartPolicy: Never
          containers:
            - name: features
              image: python:3.12-slim
              command: ["python", "-c", "print('building features')"]
              resources:
                requests: {cpu: 250m, memory: 256Mi}
```

### Inference Deployment

Serving does not need `ml-experiment`. Keep your own selector labels next to the BurnRate
labels.

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: churn-serve
  namespace: ml-serve
spec:
  replicas: 2
  selector:
    matchLabels:
      app: churn-serve
  template:
    metadata:
      labels:
        app: churn-serve
        ml-model: churn-predictor
        ml-team: growth
        ml-stage: serve
        ml-env: prod
    spec:
      containers:
        - name: serve
          image: python:3.12-slim
          command: ["python", "-m", "http.server", "8080"]
          ports:
            - containerPort: 8080
          resources:
            requests: {cpu: 250m, memory: 256Mi}
```

## Cloud examples

Cloud resources carry the same keys and values. These snippets only tag resources. They
create nothing by themselves, and the Terraform ones show only the tag and label arguments.

### AWS tags

Tag keys are case-sensitive, so use the exact lowercase keys. In Terraform, `default_tags`
puts the shared keys on everything a provider creates:

```hcl
provider "aws" {
  region = "us-east-1"

  default_tags {
    tags = {
      "ml-team" = "growth"
      "ml-env"  = "prod"
    }
  }
}

resource "aws_instance" "churn_train" {
  # ... ami, instance_type and the rest of the resource ...

  tags = {
    "ml-model"      = "churn-predictor"
    "ml-stage"      = "train"
    "ml-experiment" = "churn-xgb-v3"
  }
}
```

With the AWS CLI, on a resource that already exists:

```bash
aws ec2 create-tags --resources i-0123456789abcdef0 --tags \
  Key=ml-model,Value=churn-predictor Key=ml-team,Value=growth \
  Key=ml-stage,Value=train Key=ml-experiment,Value=churn-xgb-v3
```

Tags appear in billing data only after you **activate them as cost allocation tags** in the
Billing console. In the FOCUS export they arrive as `user:ml-model` and so on, and BurnRate
strips the `user:` prefix. Activation is not retroactive, so activate the keys before you need
the data.

### GCP labels

GCP label keys are lowercase already. Use the same keys and values:

```hcl
resource "google_compute_instance" "churn_train" {
  # ... name, machine_type, zone, boot_disk, network_interface ...

  labels = {
    "ml-model"      = "churn-predictor"
    "ml-team"       = "growth"
    "ml-stage"      = "train"
    "ml-experiment" = "churn-xgb-v3"
  }
}
```

With `gcloud`, on a VM that already exists:

```bash
gcloud compute instances add-labels churn-train --zone=us-central1-a \
  --labels=ml-model=churn-predictor,ml-team=growth,ml-stage=train,ml-experiment=churn-xgb-v3
```

Labels flow into the BigQuery billing export as `labels` (`{key, value}` pairs). GCP labels
allow `_`, but BurnRate values do not, so keep to the pattern above.

## MLflow runs

Tag every MLflow run with `ml-model`, and ideally `ml-team` too. Runs without an `ml-model`
tag are not attributed. Name the experiment exactly as the `ml-experiment` label:

```python
import mlflow

mlflow.set_experiment("churn-xgb-v3")  # equals the ml-experiment label
with mlflow.start_run(tags={"ml-model": "churn-predictor", "ml-team": "growth"}):
    ...
```

## Checking your labels

Before applying a manifest, run the same checks locally with the Kyverno CLI:

```bash
kyverno apply deploy/policies/kyverno/require-ml-labels.yaml --resource my-job.yaml
```

The policies' own tests run with `make -f make/kyverno.mk policy-test`: `kyverno test`, then
`check_failures.py`, which requires every expected denial (by namespace, kind and name),
no other denial, and zero evaluation errors. Once the root Makefile
includes `make/kyverno.mk`, `make policy-test` works too.

In a cluster, sandbox findings appear as policy reports:

```bash
kubectl get policyreports -n ml-sandbox
```
