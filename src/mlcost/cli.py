"""The ``mlcost`` command line.

Task 0.1 provides the entry point plus ``version`` and ``migrate``. Task 4.3 (Codex) adds
``run``, ``serve``, ``report``, ``model``, ``unallocated``, ``budgets``, ``check-budget`` and
``gen-billing`` (BUILD_PLAN section 4.3). Exit codes for every command: 0 success, 2 bad input
or upstream error, 3 budget threshold exceeded (``check-budget`` only).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from mlcost import __version__

app = typer.Typer(
    name="mlcost",
    help="BurnRate: know what every ML model costs.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)


@app.callback()
def _root() -> None:
    """BurnRate: know what every ML model costs."""


@app.command()
def version() -> None:
    """Print the mlcost version."""
    typer.echo(__version__)


@app.command()
def migrate(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to mlcost.yaml (default: $MLCOST_CONFIG, else ./mlcost.yaml).",
        ),
    ] = None,
) -> None:
    """Apply contracts/schema.sql to the database idempotently."""
    from mlcost.config import load_config
    from mlcost.db import migrate_url

    try:
        cfg = load_config(config)
        result = migrate_url(cfg.database_url.get_secret_value())
    except Exception as exc:  # report any failure as one line, never a traceback with secrets
        typer.echo(f"migration failed: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=2) from None
    state = "applied" if result.changed else "already up to date"
    typer.echo(f"schema {state} (sha256 {result.checksum[:12]})")


def main() -> None:
    """Console-script entry point (``mlcost``)."""
    app()


if __name__ == "__main__":
    main()
