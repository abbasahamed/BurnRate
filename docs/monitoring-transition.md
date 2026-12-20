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

## Ingestion freeze and rollback gates

The preflight blocks even an independent OpenCost upgrade. Keep the shared
cluster unchanged until a coordinated maintenance window, a tested restore
and collector protection against shrinking finalized days are available. The OpenCost collector now has that protection (decision C13: set `history_floor` to the recorded switch instant); it does not replace the backup and restore requirements.

Before the switch, ingest and freeze all closed UTC days. Save the database
snapshot and watermark together. Export hourly and daily per-model
inference_requests_total ranges, raw OpenCost allocation responses and
query parameters outside kind. Record checksums, UTC coverage and gaps.
These files support comparisons and a rehearsed offline replay of covered
intervals only. They cannot recover the full TSDB. Keep the verified full
backup required above for the shared cluster.

Record both UTC endpoints of any gap and the exact switch time. A nonempty
OpenCost result can contain only post-switch samples. Replacing an existing
day with that result can silently reduce recorded costs. Exclude every UTC
day touching the transition from automated replay, including overlapping
watermark retries. Resume only on independently verified complete windows.
Restore missing history in isolation and compare day totals and coverage
before authorizing any manual replacement.

Before maintenance, record release revisions, effective values, reader
routing, versioned images and the healthy prior endpoint. Rehearse rollback
on the isolated copy. If samples, allocations, MLflow run counts or PVC
identities diverge, stop the rollout and keep ingestion paused. Switch
readers back to the preserved healthy endpoint using the saved routing.
If unavailable, restore the verified backup into a separate store and
validate the same historical queries before routing. Restore the matching
database snapshot and cursor if bad writes occurred, checking for later
valid writes first. Keep both stores until the owner signs off. Reverting
to emptyDir alone cannot recover data. Do not roll back a storage template
in place or delete claims.

## Resolution experiment

1. Before cutover, save a fixed closed UTC interval containing known short
   Jobs, their start/end times, node names and a long-running control.
   Record the 300-second baseline, query parameters, versions and cache state.
2. On identical restored samples compare 300 and 60 seconds with only
   resolution varied. Use equal cache warmup, concurrency and scrape cadence.
   Run 20 repeated allocation requests per setting. Record detected Jobs
   by duration bucket, missing IDs, allocated seconds, per-model and idle
   dollars, and total differences. Five times the query points need not
   give five times the accuracy.
3. Record median and p95 latency, errors, Prometheus and OpenCost CPU and
   peak RSS, query sample counts, scrape gaps and disk headroom. Repeat
   a closed-window check after cutover. Stop on failed scrapes, timeouts,
   resource pressure or unexplained cost drift. Retain the baseline until
   the collector owner accepts coverage and load. Do not compare disjoint
   histories as proof of improvement or rely on 60 seconds for billing yet.
