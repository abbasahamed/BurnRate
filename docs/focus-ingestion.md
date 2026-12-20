# Billing imports

Use a single authoritative export per source and database. Install the aws or gcp
extra only when using that adapter. Local files use the core dependencies.

```python
from datetime import UTC, datetime
from os import environ
from mlcost.collectors.focus import FocusCollector
from mlcost.models import Source

collector = FocusCollector(
    Source.AWS_FOCUS, environ["MLCOST_DATABASE_URL"], uri="/data/current-export"
)
result = collector.collect(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
```

## AWS

Supply a file, a directory or a dedicated S3 prefix ending in a slash. The
standalone reader filters by modification time. The collector uses charge
start in the requested half-open UTC window. Keep the complete current export
in that location. Do not mix archived revisions with the current snapshot.
An omitted object in a nonempty listing is a removal. Publish only finished
exports and avoid running collection during multipartition replacement.

The cursor records covered windows, object identity, ETag (local SHA-256)
and contributed hashes. A replacement can change earlier windows. Only
hashes that disappear from every part are deleted, even if several objects
share a charge. Identical source rows collapse under the contract's unique
key. Extending coverage rereads objects. The in-memory snapshot and JSONB
hash inventory grow with row count. Size them before importing large exports.
An empty listing cannot replace an existing snapshot.

## Google Cloud

Use Source.GCP_BILLING and project, dataset and table keyword arguments.
GKE requires a [detailed billing export](https://cloud.google.com/billing/docs/how-to/export-data-bigquery-tables/detailed-usage).
A standard table is permitted with track_gke=False only for accounts without
tracked GKE nodes. Match a zonal instance path to its name when available,
otherwise preserve the original identifier. Validate node IDs against the
deployment before relying on reconciliation. SKU description remains in the
source frame and hash because the frozen table stores only the SKU ID.

The adapter prints a dry-run estimate **then executes the bounded query**
when invoked with a real client. The estimate is not a spending limit.
Use a fake client in tests. Replays deduplicate by full source row. Corrections
must arrive as additional billing entries. In-place BigQuery replacement is
outside this adapter's append-only model.

## Failure and retries

Collectors write rows, stale deletions and progress together. A concurrent
change aborts the stale attempt. Retry the entire window. Returned UTC days
cover inserts and removals through the exclusive end. A pure replay returns
zero writes and no days. On malformed rows, inspect collector.rejected in
memory. Never log or commit its raw billing data. Correct the source and retry.
No partial snapshot is committed. The shared normaliser also returns valid
items and dead letters separately for inspection.
