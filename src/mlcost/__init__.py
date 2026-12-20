"""BurnRate (package ``mlcost``): FinOps for machine learning.

Attributes Kubernetes and cloud spend to ML models, experiments, teams and stages by joining
OpenCost allocation, FOCUS billing exports and MLflow metadata. See ``AGENTS.md`` for the
architecture and ``contracts/`` for the shared contract.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("mlcost")
except PackageNotFoundError:  # running from a source tree without an install
    __version__ = "0+unknown"

__all__ = ["__version__"]
