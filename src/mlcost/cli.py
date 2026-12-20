"""The ``mlcost`` command line.

Task 0.1 provides the entry point plus ``version`` and ``migrate``. Task 2.3 (Codex) adds
``gen-billing`` as a thin wrapper over :mod:`mlcost.generators.synthetic_billing`. Task 4.3
(Codex) adds ``run``, ``serve``, ``report``, ``model``, ``unallocated``, ``budgets`` and
``check-budget`` (BUILD_PLAN section 4.3). Exit codes for every command: 0 success, 2 bad input
or upstream error, 3 budget threshold exceeded (``check-budget`` only).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, NoReturn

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
    from mlcost.db import connect, migrate

    # Each stage reports failures as one fixed, allowlisted line: raw exception text can embed
    # configuration input (a connection string, a YAML line, pydantic's input_value).
    try:
        cfg = load_config(config)
    except Exception as exc:
        _fail(describe_config_error(exc))
    url = cfg.database_url.get_secret_value()
    problem = check_database_url(url)
    if problem:
        _fail(problem)
    try:
        conn = connect(url)
    except Exception as exc:
        _fail(describe_connection_error(exc))
    try:
        with conn:
            result = migrate(conn)
    except Exception as exc:
        _fail(describe_schema_error(exc))
    state = "applied" if result.changed else "already up to date"
    typer.echo(f"schema {state} (sha256 {result.checksum[:12]})")


def _fail(message: str) -> NoReturn:
    typer.echo(f"migration failed: {message}", err=True)
    raise typer.Exit(code=2)


URL_HIDDEN = "check MLCOST_DATABASE_URL; its value is never shown"

# Pydantic error types whose messages never contain the input (with include_input=False they
# name only the field's constraint). Any other type, such as a custom validator's
# "value_error", is reported by its type code alone.
SAFE_VALIDATION_TYPES = frozenset(
    {
        "missing",
        "extra_forbidden",
        "string_type",
        "string_too_short",
        "string_too_long",
        "string_pattern_mismatch",
        "enum",
        "literal_error",
        "bool_type",
        "bool_parsing",
        "int_type",
        "int_parsing",
        "int_from_float",
        "greater_than",
        "greater_than_equal",
        "less_than",
        "less_than_equal",
        "list_type",
        "dict_type",
        "model_type",
        "too_short",
        "too_long",
    }
)


def describe_config_error(exc: BaseException) -> str:
    """One line for a configuration failure, built only from allowlisted parts."""
    from pydantic_settings import SettingsError

    from mlcost.config import ConfigError

    if isinstance(exc, ValidationError):
        problems = []
        for err in exc.errors(include_url=False, include_input=False, include_context=False):
            where = ".".join(str(part) for part in err["loc"]) or "config"
            what = err["msg"] if err["type"] in SAFE_VALIDATION_TYPES else err["type"]
            problems.append(f"{where}: {what}")
        return f"invalid configuration: {'; '.join(problems)}"
    if isinstance(exc, yaml.YAMLError):
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        return f"invalid YAML{where} (the file's contents are not shown)"
    if isinstance(exc, FileNotFoundError | ConfigError | SettingsError):
        return f"{type(exc).__name__}: {exc}"  # messages written by mlcost / pydantic-settings
    if isinstance(exc, OSError):
        return f"cannot read the config file {exc.filename}: {exc.strerror}"
    return f"{type(exc).__name__} while loading the configuration (details withheld)"


def check_database_url(url: str) -> str | None:
    """Return a fixed message when the URL cannot be a valid libpq connection string."""
    from psycopg.conninfo import conninfo_to_dict

    try:
        params = conninfo_to_dict(url)
    except Exception:  # psycopg.ProgrammingError, UnicodeDecodeError, ...
        return f"the database URL is malformed ({URL_HIDDEN})"
    port = str(params.get("port", "") or "")
    if port and not all(part.isdigit() for part in port.split(",")):
        return f"the database URL is malformed: the port is not a number ({URL_HIDDEN})"
    return None


def describe_connection_error(exc: BaseException) -> str:
    """One line for a failed connection; never the driver's text, which echoes the URL.

    libpq reports connection failures without a SQLSTATE, so the category is read from its
    English message (matched, never printed). A localised server falls back to the generic
    "could not connect" category, which is still correct.
    """
    import psycopg

    if isinstance(exc, psycopg.OperationalError):
        pgconn = getattr(exc, "pgconn", None)
        raw = getattr(pgconn, "error_message", b"") or b""
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        if "authentication failed" in text:
            return f"database authentication failed ({URL_HIDDEN})"
        if "database" in text and "does not exist" in text:
            return f"the database does not exist ({URL_HIDDEN})"
        return f"could not connect to the database: server unreachable or refused ({URL_HIDDEN})"
    if isinstance(exc, psycopg.ProgrammingError | ValueError | UnicodeError):
        return f"the database URL is malformed ({URL_HIDDEN})"
    return f"could not connect to the database: {type(exc).__name__} ({URL_HIDDEN})"


def describe_schema_error(exc: BaseException) -> str:
    """One line for a failure while applying the schema: error class and SQLSTATE only."""
    sqlstate = getattr(exc, "sqlstate", None)
    code = f", SQLSTATE {sqlstate}" if sqlstate else ""
    return f"could not apply the schema ({type(exc).__name__}{code})"


def main() -> None:
    """Console-script entry point (``mlcost``)."""
    app()


@app.command()
def gen_billing(
    out_dir: Path = Path("data/synthetic"),
    days: int = 90,
    seed: int = 42,
    end_day: str | None = None,
    spike_day: str | None = None,
    node: list[str] | None = None,
    gpu_node: list[str] | None = None,
    nodes_from_kubectl: bool = False,
) -> None:
    """Write synthetic billing. Dates are inclusive ISO UTC days. Repeat --node for each node."""
    from datetime import date
    from subprocess import SubprocessError

    from mlcost.generators.synthetic_billing import discover_nodes, generate

    try:
        gpu = set(gpu_node or [])
        if nodes_from_kubectl:
            if node or gpu:
                raise ValueError
            node, gpu = discover_nodes()
        truth = generate(
            out_dir,
            days,
            seed,
            date.fromisoformat(end_day) if end_day else None,
            node,
            spike_day=date.fromisoformat(spike_day) if spike_day else None,
            gpu_nodes=gpu,
        )
    except (OSError, ValueError, OverflowError, SubprocessError, KeyError, TypeError):
        typer.echo(
            "Check dates, days, output directory and node selection or kind context.", err=True
        )
        raise typer.Exit(code=2) from None
    typer.echo(str(truth))


if __name__ == "__main__":
    main()
