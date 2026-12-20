# Local monitoring storage transition

## Fresh installations

The pinned kube-prometheus-stack chart maps
`prometheus.prometheusSpec.storageSpec.volumeClaimTemplate` into the
Prometheus resource's `spec.storage.volumeClaimTemplate`. A new cluster
requests one 8 GiB ReadWriteOnce claim using kind's standard local-path
class. The sample retention targets are seven days and 6 GiB, whichever
comes first. Leave room for WAL, head data and compaction. These settings
are neither a disk quota nor a guaranteed seven-day archive. Watch node
and host free space. The local class binds when a consumer is scheduled,
does not support expansion here and deletes the backing volume on claim
deletion. A PVC survives Pod replacement but cannot protect against loss
of the kind node or cluster. Keep independent backups.

OpenCost chart 2.5.37 maps
`opencost.exporter.prometheusDataSource.queryResolutionSeconds` to
`PROMETHEUS_QUERY_RESOLUTION_SECONDS=60`. Prometheus still scrapes every
30 seconds. Smaller query steps may improve short-job visibility and
increase query load. Jobs can still be missed or quantized. No setting
recovers expired samples or guarantees that cached allocations are rebuilt.
Record the switch instant in UTC and compare equivalent closed windows
before relying on the new collector data.

## Existing shared cluster

**Do not run a Helm upgrade during live collection.** An ordinary
`make up` refuses to convert an existing ephemeral installation or change
a different claim layout. Running Helm directly bypasses this protection.
The current emptyDir is removed with its Pod. Adding a volume claim template
can require replacing the operator-managed StatefulSet. A Helm rollback
cannot restore deleted history. Do not delete the cluster, the old Pod,
the MLflow PVC or the PostgreSQL PVC as a migration shortcut.

1. Coordinate an explicit maintenance window with the collector owner.
   Finish live verification first. Record the collector watermark, pause
   scheduled ingestion and agree on a backfill interval. Check storage,
   immutable claim templates, owner references, node placement, available
   space for a second copy and retention settings before proceeding.
2. Inventory series and oldest timestamps. Save representative historical
   queries and range results, including request counters and allocation
   windows. Record MLflow's PVC UID, experiment and run counts independently.
   These exports are validation samples, not a full backup.
3. Protect the complete TSDB outside the cluster before any restart.
   The current admin API is disabled. Enabling it by restarting this Pod
   could destroy the data. Do not copy a live changing directory and
   assume it is consistent. Arrange a supported consistent filesystem
   snapshot including WAL and head or an independently validated historical
   transfer to a second store. Restore into isolated storage and replay
   with the same Prometheus version. Verify time range, series counts,
   sample values and WAL recovery. **Stop if a verified restore is unavailable.**
4. Rehearse the operator transition on a disposable copy before touching
   shared data. Plan a parallel PVC-backed instance with distinct identity
   and no duplicate alert delivery. Validate the historical restore and
   recent scrape overlap before routing readers. Never mount one writable
   TSDB from two Prometheus processes. Preserve the old endpoint and
   external backup until the new one passes acceptance. Coordinate the
   final operator-managed cutover separately. This PR does not automate it.
5. Once storage is safely migrated, schedule the OpenCost rollout and
   restart its forwards if needed. Run the checks below and repeat the
   recorded history queries. Verify MLflow PVC identity and runs, compare
   OpenCost latency and costs, and resume ingestion with the agreed overlap.
   If history or health checks fail, keep ingestion paused, revert readers
   to the verified prior store and restore from the validated backup.
   Never erase a claim to force an upgrade.

## Read-only checks

```bash
kubectl --context kind-mlcost get storageclass
kubectl --context kind-mlcost get pvc -A
kubectl --context kind-mlcost -n monitoring get prometheus -o yaml
scripts/check-monitoring.sh preflight
# Only expect these to pass after cutover or on a fresh installation
scripts/check-monitoring.sh live
scripts/check-platform.sh
```

The live check verifies the actual Prometheus data mount, claim binding,
storage class, capacity request, retention and rolled-out OpenCost environment.
It cannot prove historical continuity. Compare pre- and post-cutover series.
For macOS MLflow forwards use 127.0.0.1:5000 explicitly to avoid AirPlay on IPv6.
