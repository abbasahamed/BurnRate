"""Shared API dependencies: window parsing, group-by validation, DB access, admin auth.

Task 3.3 (Claude Code). ``window`` syntax and the ``group_by`` allow-list are defined in
``contracts/openapi.yaml``; the admin token is compared in constant time
(``hmac.compare_digest``).
"""

from __future__ import annotations

from datetime import date

from mlcost.models import GroupByKey, Window


def parse_window(spec: str, today: date) -> Window:
    """Resolve ``today | yesterday | mtd | <N>d | YYYY-MM-DD,YYYY-MM-DD`` to inclusive UTC days."""
    raise NotImplementedError("Task 3.3: window parsing")


def parse_group_by(spec: str) -> list[GroupByKey]:
    """Parse a comma-separated group_by against the allow-list (order kept, duplicates removed)."""
    raise NotImplementedError("Task 3.3: group_by parsing")


def require_admin_token(provided: str | None, expected: str | None) -> None:
    """Raise HTTP 401 unless ``provided`` equals ``expected`` (constant-time compare)."""
    raise NotImplementedError("Task 3.3: admin token check")
