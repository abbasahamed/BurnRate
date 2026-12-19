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
