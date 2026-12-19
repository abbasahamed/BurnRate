# Changelog

All notable changes to BurnRate are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

Every change to `contracts/` or `src/mlcost/models.py` needs an entry under **Contract**.

## [Unreleased]

### Added

- Repository scaffold, Python project (`mlcost` package and CLI), and multi-agent working rules
  (`AGENTS.md`, `CLAUDE.md`, `docs/build-log.md`). Task 0.1.

### Contract

- Initial contract v1 (task 0.1): `contracts/labels.md`, `contracts/schema.sql` (10 tables,
  6 views), `contracts/openapi.yaml`, `contracts/metrics.md`, `contracts/focus_columns.md` and
  `src/mlcost/models.py`. Differences from BUILD_PLAN section 8, and the reasons for them, are
  listed in `docs/contract-decisions.md`.
- Review corrections (task 0.1A, `docs/contract-decisions.md` R1 to R18): money and quantity
  types reject floats and enforce column precision; `to_money` checks overflow after rounding;
  `k8s_allocations` key includes `node`; billing periods must have positive length; zero
  denominator and signed residual rules for reconciliation; `mlcost_round_half_even` SQL
  function; conservation tolerance capped at 0.01; display amounts are exactly 2 places;
  `AllocationResult` and the `check_conservation` `cfg` parameter; model-aware experiment join;
  stricter budget checks; secrets refused in YAML.
