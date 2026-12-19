"""Script shim for the synthetic billing generator (task 2.3).

The implementation lives in :mod:`mlcost.generators.synthetic_billing` so the installed
``mlcost gen-billing`` command can import it. Run either form:

    uv run python generators/synthetic_billing.py --help
    uv run mlcost gen-billing --help        # once task 2.3 adds the thin Typer wrapper
"""

import sys

from mlcost.generators.synthetic_billing import main

if __name__ == "__main__":
    sys.exit(main())
