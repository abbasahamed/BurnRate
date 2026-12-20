"""Workload tests need the image dependencies (scikit-learn, FastAPI, MLflow client).

Run them with:  make -f make/workloads.mk workloads-test
"""

import sys
from pathlib import Path

WORKLOADS = Path(__file__).resolve().parents[1]
for path in (WORKLOADS, WORKLOADS / "images" / "trainer", WORKLOADS / "images" / "inference"):
    sys.path.insert(0, str(path))
