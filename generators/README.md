# Synthetic billing

Run `uv run mlcost gen-billing` for 90 UTC days ending yesterday, seed 42.
Reproduce a fixed window with the locked dependencies using

```sh
uv run mlcost gen-billing --days 90 --end-day 2026-06-30 --seed 42 \
  --spike-day 2026-06-01 --out-dir data/synthetic
```

The end day is inclusive. The default spike falls at zero-based day
`days // 2`. It multiplies that day's seeded reco-ranker BigQuery volume
by four. The noise and GST amounts respond to the changed spend.

For end-to-end demos, run `uv run mlcost gen-billing --nodes-from-kubectl`
in the kind-mlcost context. This includes `mlcost-control-plane` alongside
both workers so every node reported by OpenCost has matching billing rows.

The two default workers are mlcost-worker and mlcost-worker2. Repeat
`--node NAME` to replace that list and use `--gpu-node NAME` to select
a listed GPU node. Alternatively, `--nodes-from-kubectl` reads all nodes
in the current kind context and uses `kind.mlcost/pool=gpu` for GPU pricing.
The first worker in lexical order gets spot pricing at 35% of list.
Other nodes pay list. CPU and GPU list rates are $0.192 and $1.006 per hour.

Each run overwrites billing.parquet and ground_truth.csv. Use a dedicated
directory. The CSV covers only model-tagged services. To recover total
effective cost, add node charges, untagged usage, tax and signed credits.
Daily storage uses a 30-day GB-month. Untagged noise targets 4–7% of usage.
GST is 18% of usage before credits. A $0.50 credit occurs on day one and
every 30 days thereafter. These are demo assumptions, not vendor invoices.
