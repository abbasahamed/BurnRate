# Local setup

Use Docker on Linux or OrbStack on Apple Silicon with at least 4 CPUs and
about 8 GiB of runtime memory. Keep disk space for images, the 2 GiB PostgreSQL
claim, 2 GiB for MLflow and an 8 GiB Prometheus claim. The kind nodes share the VM.
Do not add their reported capacities together.

Before upgrading an existing cluster, read the [monitoring transition](monitoring-transition.md).
The installer stops before changing an ephemeral Prometheus installation.

On a Mac with OrbStack running, from the repository root run

```bash
brew install kind kubectl helm jq
docker context show
docker info --format '{{.Architecture}} {{.NCPU}} {{.MemTotal}}'
df -h .
kind get clusters
make up
scripts/check-platform.sh
make status
make forward
```

The scripts also use Bash, curl and OpenSSL. Creating the cluster sets the
current context to `kind-mlcost`. Platform commands explicitly target that
context. On an existing shared cluster only the platform owner runs `make up`
and manages forwards. Other contributors can run the check independently.
It uses temporary loopback ports and waits for actual namespace costs, which
can take several scrape intervals after a cold start.

The version pins are in [versions.env](../deploy/platform/versions.env).
`make up` reuses the cluster and generated Secrets. It installs the monitoring
stack, metrics-server for `kubectl top`, OpenCost and Kyverno from upstream
charts, plus the official PostgreSQL 17 image. If the Helm index is stale,
run `helm repo update` and retry. For a cached installation set
`PLATFORM_CHART_DIR` to a directory containing the four pinned, unpacked
official charts in subdirectories named after each chart.

## Connections

| Service | Local URL after forwarding | In-cluster endpoint |
| --- | --- | --- |
| Grafana | [Grafana](http://127.0.0.1:3000) | kube-prometheus-stack-grafana.monitoring.svc:80 |
| Prometheus | [Prometheus](http://127.0.0.1:9090) | kube-prometheus-stack-prometheus.monitoring.svc:9090 |
| OpenCost | [UI](http://127.0.0.1:9091) | opencost.opencost.svc:9090 |
| OpenCost API | [Namespace costs](http://127.0.0.1:9003/allocation?window=1h&aggregate=namespace) | opencost.opencost.svc:9003 |
| PostgreSQL | Cluster only | postgres.mlcost.svc:5432 |

Run `make forward` again after installing the optional `mlflow` Service in
`mlflow` (5000) or `mlcost-api` in `mlcost` (8080). Use `make unforward` in the
same checkout to stop the recorded processes. Logs are in `.forward-*.log`.

Grafana uses the `admin` account. On macOS copy its generated password
directly to the clipboard, sign in and clear the clipboard.

```bash
kubectl --context kind-mlcost -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -D | pbcopy
# After signing in
pbcopy </dev/null
```

Dashboard ConfigMaps need `grafana_dashboard: "1"`. The `mlcost-pg` data
source reserves the name for a future read-only account. The database and
bootstrap user are both `mlcost`. The password is in key `password` of Secret
`postgres` in namespace `mlcost`. Keep this Secret paired with its PVC.

Prometheus discovers ServiceMonitors in all namespaces with metadata label
`release: kube-prometheus-stack`. Match the target Service labels in
`spec.selector` and use its named port in `spec.endpoints`. Prometheus keeps
up to seven days or 6 GiB of samples on a local PVC. The local
metrics-server accepts kind's self-signed kubelet certificates. Keep that
exception local.

## Nodes and resource checks

Use `mlcost-worker` for training and `mlcost-worker2` for serving via the
`kind.mlcost/pool` selectors `train` and `serve`. Both report `m5.xlarge`.
Use the node names and provider IDs for reconciliation. UIDs change if
someone replaces the cluster.

```bash
kubectl --context kind-mlcost get nodes -L kind.mlcost/pool,node.kubernetes.io/instance-type
kubectl --context kind-mlcost top nodes
kubectl --context kind-mlcost top pods -A
docker system df
```

Ten minutes after readiness on a 16 GiB Apple Silicon Mac, the three
nodes used 3,077 MiB and 245 millicores combined. The pods accounted for
2,540 MiB. Docker image, container and volume usage grew by about 7.58 GB
during setup. This sample excludes MLflow and sample workloads.

**Destructive cleanup** requires agreement from all cluster users.
`make down` stops this checkout's forwards and deletes the whole mlcost
cluster, including local database and monitoring data.

### Monitoring storage boundary

The 8 GiB standard claim is local to a kind node container. It can survive
Pod replacement and routine upgrades. Node loss, `make down` or deleting the
claim (Delete reclaim policy) can destroy history. Local-path does not
enforce the request as a quota. Maintain independent backups, monitor free
disk and allow extra capacity for WAL, head and compaction beyond the 6 GiB
retention target. On existing clusters the storage preflight gates **all**
Helm steps including OpenCost. Never bypass it with a direct upgrade.
Read [the transition runbook](monitoring-transition.md) before planning changes.
