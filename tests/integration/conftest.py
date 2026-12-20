"""PostgreSQL 17 for integration tests.

Two ways to get a server:

* ``MLCOST_TEST_POSTGRES_URL`` set (for example a CI service container): use that server.
  It needs a role allowed to ``CREATE DATABASE``.
* Otherwise: one throwaway ``postgres:17`` container per test session via testcontainers,
  removed afterwards. Tests are skipped, never failed, when Docker is unavailable.

Each test gets its own empty database, dropped after the test, so tests never see each
other's rows and never touch an existing database.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg import sql

POSTGRES_IMAGE = "postgres:17"
EXTERNAL_URL_ENV = "MLCOST_TEST_POSTGRES_URL"


@pytest.fixture(scope="session")
def postgres_server_url() -> Iterator[str]:
    external = os.environ.get(EXTERNAL_URL_ENV)
    if external:
        yield external
        return
    try:
        from testcontainers.community.postgres import PostgresContainer

        container = PostgresContainer(POSTGRES_IMAGE, driver=None)
        container.start()
    except Exception as exc:  # Docker missing or not running
        pytest.skip(f"Docker is not available for integration tests: {exc}")
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


@pytest.fixture
def database_url(postgres_server_url: str) -> Iterator[str]:
    """URL of a fresh, empty database dropped after the test."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(postgres_server_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    base, _, _ = postgres_server_url.rpartition("/")
    try:
        yield f"{base}/{name}"
    finally:
        with psycopg.connect(postgres_server_url, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection[Any]]:
    """A migrated database connection (autocommit, session time zone UTC)."""
    from mlcost.db import connect, migrate

    connection = connect(database_url)
    migrate(connection)
    connection.autocommit = True
    try:
        yield connection
    finally:
        connection.close()
