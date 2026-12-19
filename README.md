# BurnRate

**Know what every ML model costs.** BurnRate is an open-source FinOps platform for machine
learning. It joins Kubernetes cost allocation from [OpenCost](https://opencost.io), cloud
billing exports in the [FOCUS](https://focus.finops.org) format, and experiment metadata from
[MLflow](https://mlflow.org) to answer one question:

> How much did this model cost us, and which experiment burned the money?

> **Status:** pre-alpha. The shared contracts and project scaffold are in place. Collectors,
> the allocation engine, the API and dashboards are under active development.

## What it will do

- Attribute every dollar of Kubernetes and cloud spend to a **model, experiment, team and
  stage**, using four shared labels (`ml-model`, `ml-experiment`, `ml-team`, `ml-stage`).
- **Reconcile** OpenCost list-price estimates with what the cloud actually billed, so spot and
  committed-use discounts show up.
- Keep shared and unattributable cost **visible** (`__shared__`, `__unallocated__` with a
  reason) and enforce a **conservation invariant**: allocated + shared + unallocated equals
  the day's input cost, to the cent, every day. The input is every billing row counted once
  plus OpenCost estimates only for cost no billing row covers (exact definition in
  `contracts/metrics.md`).
- Show cost per model, per experiment and per 1,000 predictions in Grafana, with budgets,
  forecasts and alerts.

## Repository layout

| Path | Contents |
| --- | --- |
| `contracts/` | The shared contract: label taxonomy, PostgreSQL schema, OpenAPI spec, metrics, FOCUS columns |
| `src/mlcost/` | The Python package (`mlcost`): models, config, database, collectors, engine, API |
| `tests/` | Unit, contract and integration tests |
| `AGENTS.md` | Engineering rules for every contributor, human or AI |

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12. The integration tests need Docker.

```bash
uv sync --all-extras
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy src
```

The command-line tool is `mlcost`:

```bash
uv run mlcost --help
```

## License

[Apache-2.0](LICENSE)
