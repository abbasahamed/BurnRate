"""MLflow experiment and run metadata collector. Task 2.4 (Claude Code).

Lists runs updated since the watermark and maps run ID, experiment, the ``ml-model`` and
``ml-team`` tags, status, start and end times, the latest value of each metric, and params into
:class:`~mlcost.models.MLRun`, then upserts them into ``ml_runs``. Runs without an
``ml-model`` tag are kept with ``model=None``.
"""

from __future__ import annotations

from datetime import datetime

from mlcost.models import MLRun


def fetch_runs(tracking_uri: str, since: datetime) -> list[MLRun]:
    """Fetch MLflow runs updated since ``since``."""
    raise NotImplementedError("Task 2.4: MLflow metadata collector")
