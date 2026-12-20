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
and contributed hashes. A replacement can change earlier windows. Validate both UTC endpoints before excluding disjoint rows. Conflicting
aliases, missing, naive or reversed timestamps block replacement. Validate
overlapping charges even when their start belongs to another window.
Extending coverage rereads objects. An empty listing cannot replace history.

Preserve stable line IDs in the export. They contribute to the full source
hash. Equal amounts with distinct IDs survive. Repeated hashes within an
object, across parts including cached parts, or in one GCP result abort
the batch. Check for duplicated parts or obtain stable provider IDs before
retrying. Never remove a charge based on amount alone. A repeat across
successful reads remains idempotent. Ordinal identity would require a
separate contract decision.

Supply AvailabilityZone for instance IDs and instance ARNs, or a canonical
AWS provider ID. Unresolved EC2 compute rows stop collection to prevent
double counting. Check zone and instance against node providerID before use.

The review measured about 49 bytes per contributed row in the JSONB
cursor at 2,000 rows. A million rows projects to about 49 MB of cursor
data read and rewritten per run. Peak memory is higher because Python
objects, frames, hash sets and the cursor coexist. No million-row RSS
measurement or production capacity guarantee exists. A 2,000-row synthetic CSV snapshot peaked at 3,967,260
Python-traced bytes with a 136,330-byte uncompressed JSON representation.
This excludes native allocations and database memory. This design is for
local fixtures. Revisit indexed ownership with a contract review before
large deployments.

## Google Cloud

Use Source.GCP_BILLING and project, dataset and table keyword arguments.
GKE requires a [detailed billing export](https://cloud.google.com/billing/docs/how-to/export-data-bigquery-tables/detailed-usage).
A standard table is permitted with track_gke=False only for accounts without
tracked GKE nodes. Match a zonal instance path to its name when available,
otherwise preserve the original identifier. Validate node IDs against the
deployment before relying on reconciliation. SKU description remains in the
source frame and hash because the frozen table stores only the SKU ID.

Set a positive integer maximum_bytes_billed on FocusCollector or
read_gcp_billing. Execution requires a dry-run estimate within that cap.
The execution job enforces the same byte limit independently.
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
