"""Migration runner behaviour that needs no database."""

from __future__ import annotations

import hashlib

from factories import CONTRACTS
from mlcost.db import MigrationResult, load_schema_sql, schema_checksum


def test_runner_applies_exactly_the_contract_file() -> None:
    assert load_schema_sql() == (CONTRACTS / "schema.sql").read_text(encoding="utf-8")


def test_checksum_is_sha256_of_the_schema_text() -> None:
    sql = load_schema_sql()
    assert schema_checksum(sql) == hashlib.sha256(sql.encode()).hexdigest()
    assert schema_checksum(sql) != schema_checksum(sql + "\n")


def test_migration_result_reports_change() -> None:
    assert MigrationResult(checksum="a", previous_checksum=None).changed
    assert MigrationResult(checksum="a", previous_checksum="b").changed
    assert not MigrationResult(checksum="a", previous_checksum="a").changed
