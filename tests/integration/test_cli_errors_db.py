"""BR-REVIEW-001 residual: real PostgreSQL failures map to fixed, secret-free CLI messages."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from typer.testing import CliRunner

from mlcost.cli import app

pytestmark = pytest.mark.integration

runner = CliRunner()
CANARY = "SYNTH-CANARY-db77"


def _with(
    url: str, *, password: str | None = None, user: str | None = None, dbname: str | None = None
) -> str:
    parts = urlsplit(url)
    host = f"{parts.hostname}:{parts.port}"
    netloc = f"{user or parts.username}:{password or parts.password}@{host}"
    path = f"/{dbname}" if dbname else parts.path
    return urlunsplit((parts.scheme, netloc, path, "", ""))


def _migrate(monkeypatch: pytest.MonkeyPatch, url: str) -> str:
    monkeypatch.setenv("MLCOST_DATABASE_URL", url)
    result = runner.invoke(app, ["migrate"])
    assert result.exit_code == 2
    assert CANARY not in result.stdout
    assert CANARY not in result.stderr
    return result.stderr


def test_001_wrong_password_reports_authentication_failure(
    postgres_server_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = _migrate(monkeypatch, _with(postgres_server_url, password=CANARY))
    assert "database authentication failed" in stderr


def test_001_missing_database_is_named_as_such(
    postgres_server_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = _migrate(monkeypatch, _with(postgres_server_url, dbname=f"no_{CANARY[-4:]}_db"))
    assert "the database does not exist" in stderr


@pytest.fixture
def unprivileged_url(postgres_server_url: str, database_url: str) -> Iterator[str]:
    """A login role with no CREATE right on the fresh database's public schema."""
    role = f"r_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(postgres_server_url, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(CANARY)
            )
        )
    try:
        yield _with(database_url, user=role, password=CANARY)
    finally:
        with psycopg.connect(postgres_server_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def test_001_schema_failure_reports_class_and_sqlstate_only(
    unprivileged_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = _migrate(monkeypatch, unprivileged_url)
    assert "could not apply the schema (InsufficientPrivilege, SQLSTATE 42501)" in stderr
