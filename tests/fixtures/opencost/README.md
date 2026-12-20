# OpenCost fixtures

Genuine `GET /allocation` responses captured from the `kind-mlcost` platform (OpenCost 1.122.0,
`PROMETHEUS_QUERY_RESOLUTION_SECONDS=300`) on 2026-12-20 around 09:28 UTC, through the Kubernetes API
service proxy. Nothing was edited except JSON re-indentation. The cluster only existed from
2026-12-20 01:10 UTC, so the one captured day is a partial day (window end is in the future).

| File | Query (`window=2026-12-20T00:00:00Z,2026-12-21T00:00:00Z&accumulate=true&includeIdle=true&idleByNode=true`) |
| --- | --- |
| `allocation_2026-12-20_pod.json` | `aggregate=namespace,pod`: what the collector requests |
| `allocation_2026-12-20_model.json` | `aggregate=label:ml-model`: model-level view, used to cross-check |
| `allocation_2026-12-20_node.json` | `aggregate=node`: node names and `providerID`s |
| `allocation_empty_day.json` | the day before the cluster existed (`{"code":200,"data":[{}]}`) |

Facts these fixtures record (and the collector relies on):

* Label keys are sanitised (`ml-model` is `ml_model`).
* The idle allocation is **one** cluster-level `__idle__` with no `namespace`, `node` or
  `providerID`: OpenCost 1.122 ignores `idleByNode=true` for `/allocation` here. Per-node idle
  rows only exist if a future OpenCost version returns `properties.node` on them.
* Node `providerID` is `kind://docker/<cluster>/<node>`, not the `kind://<node>` the contract uses.
* Orphan PVC cost arrives as `<ns>-unmounted-pvcs` pods with container `__unmounted__` and no node.
