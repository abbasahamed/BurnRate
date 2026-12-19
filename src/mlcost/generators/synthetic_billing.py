"""Synthetic FOCUS billing generator with ground truth. Task 2.3 (Codex).

Writes deterministic FOCUS-shaped Parquet (same seed gives byte-identical files) plus a
ground-truth CSV, for N days ending yesterday (UTC). Exposed as ``mlcost gen-billing``.

Placement note (task 0.1): BUILD_PLAN section 7 lists ``generators/synthetic_billing.py`` at
the repository root, but the installed ``mlcost`` CLI (container image, CronJob) can only
import code inside the package. The implementation therefore lives here, and the root
``generators/synthetic_billing.py`` is a thin script that calls :func:`main`.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path


def generate(
    out_dir: Path,
    days: int = 90,
    seed: int = 42,
    end_day: date | None = None,
    node_names: list[str] | None = None,
) -> Path:
    """Write synthetic billing and ground truth under ``out_dir``; return the ground-truth CSV."""
    raise NotImplementedError("Task 2.3: synthetic billing generator")


def main(argv: list[str] | None = None) -> int:
    """Script entry point."""
    raise NotImplementedError("Task 2.3: synthetic billing generator CLI")
