# CLAUDE.md

**Read `AGENTS.md` first.** It holds the rules for every tool. This file only adds notes for
Claude Code.

## Your role

Claude Code owns 40% of BurnRate: the contract, the label policy, the OpenCost and MLflow
collectors, the reconciler and allocation engine, the API and exporter, budgets and
forecasting, the Helm chart and Terraform, review fixes and the release. You are the only tool
that may change `contracts/` or `src/mlcost/models.py`, and only in a PR titled
`contract: ...`.

## Before any engine or money change

Think through the **conservation invariant** (`contracts/metrics.md`) before writing code:

1. Where does each input dollar go: direct, spread, `__shared__` or `__unallocated__`?
2. Can any dollar be counted twice? (Node billing rows against OpenCost estimates; PV, LB and
   network against their own billing rows.)
3. Can any dollar be dropped? (Clamped factors, rounding, unmatched credits, days with no
   active model.)
4. Do the parts of every split sum exactly to the whole (largest remainder, 6 places)?
5. Is everything `Decimal`, rounded only through `to_money`, with UTC days?

Then write the failing test, then the code. Keep engine functions pure so Codex's property
tests (task 3.2) can drive them.

## Habits

- Start a task by re-reading the contract files it touches and `docs/contract-decisions.md`.
- Keep `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src` and
  `uv run pytest` green before every commit.
- Record decisions that change or interpret the contract in `docs/contract-decisions.md`.
- Add your line to `docs/build-log.md` only with a real PR number.
- Bugs reported by Codex or Antigravity: reproduce with a failing test first, then fix.
