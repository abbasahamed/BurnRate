"""FastAPI application. Task 3.3 (Claude Code).

Serves every path in ``contracts/openapi.yaml`` from the SQL views in ``contracts/schema.sql``,
with response models from :mod:`mlcost.models`, and mounts ``/metrics`` from
:mod:`mlcost.exporter`. A contract test checks that the generated schema is a superset of the
OpenAPI contract.
"""

from __future__ import annotations

from fastapi import FastAPI

from mlcost.config import MlcostConfig


def create_app(config: MlcostConfig | None = None) -> FastAPI:
    """Build the API application."""
    raise NotImplementedError("Task 3.3: FastAPI app")
