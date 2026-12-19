"""The ``mlcost`` command line.

Task 0.1 provides the entry point plus ``version`` and ``migrate``. Task 2.3 (Codex) adds
``gen-billing`` as a thin wrapper over :mod:`mlcost.generators.synthetic_billing`. Task 4.3
(Codex) adds ``run``, ``serve``, ``report``, ``model``, ``unallocated``, ``budgets`` and
``check-budget`` (BUILD_PLAN section 4.3). Exit codes for every command: 0 success, 2 bad input
or upstream error, 3 budget threshold exceeded (``check-budget`` only).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated
from urllib.parse import unquote, urlsplit

import typer
import yaml
from pydantic import ValidationError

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
        typer.echo(f"migration failed: {safe_error(exc)}", err=True)
        raise typer.Exit(code=2) from None
    state = "applied" if result.changed else "already up to date"
    typer.echo(f"schema {state} (sha256 {result.checksum[:12]})")


SECRET_ENV_VARS = ("MLCOST_DATABASE_URL", "MLCOST_ADMIN_TOKEN")


def _secret_values() -> list[str]:
    """Every secret string a message could contain: the raw values and URL passwords."""
    found: list[str] = []
    for name in SECRET_ENV_VARS:
        value = os.environ.get(name, "")
        found.append(value)
        try:
            password = urlsplit(value).password or ""
        except ValueError:  # malformed URL (for example a non-numeric port)
            password = value.rpartition("@")[0].rpartition(":")[2]
        found += [password, unquote(password)]
    return sorted({s for s in found if s}, key=len, reverse=True)


def safe_error(exc: BaseException) -> str:
    """Describe a failure in one line without any secret.

    Pydantic and database-driver messages can embed raw input (``input_value=...``, a
    connection string), and YAML errors quote the offending line. Validation errors are
    reported by field and message only, YAML errors by position only, and anything else has
    every known secret value replaced by ``***``.
    """
    if isinstance(exc, ValidationError):
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'config'}: {err['msg']}"
            for err in exc.errors(include_url=False, include_input=False, include_context=False)
        )
        return f"invalid configuration: {problems}"
    if isinstance(exc, yaml.YAMLError):
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        return f"invalid YAML{where}: {getattr(exc, 'problem', None) or 'syntax error'}"
    message = f"{type(exc).__name__}: {exc}"
    for secret in _secret_values():
        message = message.replace(secret, "***")
    return message


def main() -> None:
    """Console-script entry point (``mlcost``)."""
    app()


if __name__ == "__main__":
    main()
