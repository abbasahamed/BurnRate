# Build log

BurnRate is built by three AI coding tools working in parallel lanes, with a human
maintainer reviewing and merging. This log is the record of who built what, and the proof of
the planned 40 / 30 / 30 effort split (Claude Code / Antigravity / Codex, 100 points in total).

**Rule:** every merged PR adds one row. Use the real PR number once GitHub assigns it; until a
PR exists, write `pending` and fill the number in when it is opened. Never guess a number.

| PR | tool | task ID | points |
| --- | --- | --- | --- |
| [PR #1](https://github.com/abbasahamed/BurnRate/pull/1) | Claude Code | 0.1 | 4 |
| [PR #3](https://github.com/abbasahamed/BurnRate/pull/3) | Codex | 1.1 | 5 |

## Running totals (merged PRs only)

| Tool | Planned | Merged |
| --- | --- | --- |
| Claude Code | 40 | 4 |
| Antigravity | 30 | 0 |
| Codex | 30 | 0 |

## Notes

### Task 0.1: scaffold and shared contracts (Claude Code, 4 points)

Foundation branch `cc/scaffold`, PR #1.

- Repository layout from the build plan; future modules are typed stubs that raise
  `NotImplementedError` and name their task.
- Contract v1: `contracts/labels.md`, `schema.sql` (10 tables, 6 views), `openapi.yaml`,
  `metrics.md`, `focus_columns.md`, and `src/mlcost/models.py`. Nineteen plan
  inconsistencies were resolved and eight ambiguities flagged; see `docs/contract-decisions.md`.
- Python project with uv (Python 3.12, `uv.lock`), Ruff, strict mypy and pytest; `mlcost` CLI
  with `version` and `migrate`; idempotent, advisory-locked migration runner in `db.py`.
- `AGENTS.md`, `CLAUDE.md` and this log.
- Tests: unit (money precision, models, config, CLI), contract consistency across all
  contract files, and integration tests on PostgreSQL 17 (migration idempotency, concurrency,
  constraints, all six views against a hand-computed dataset).
