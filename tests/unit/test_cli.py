"""The mlcost CLI imports, registers its console script, and prints help."""

from __future__ import annotations

import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mlcost import __version__
from mlcost.cli import app

runner = CliRunner()


def test_help_lists_the_task_0_1_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "version" in result.output
    assert "migrate" in result.output


def test_no_arguments_shows_help() -> None:
    result = runner.invoke(app, [])
    assert "Usage" in result.output


def test_version_matches_the_package() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.output.strip() == __version__
    assert __version__ != "0+unknown"


def test_console_script_is_registered() -> None:
    scripts = {ep.name: ep.value for ep in entry_points(group="console_scripts")}
    assert scripts.get("mlcost") == "mlcost.cli:main"


def test_module_runs_as_a_process() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "mlcost.cli", "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "BurnRate" in proc.stdout


def test_migrate_with_a_missing_config_exits_2_without_a_traceback(isolated_env: Path) -> None:
    result = runner.invoke(app, ["migrate", "--config", str(isolated_env / "missing.yaml")])
    assert result.exit_code == 2
    assert "migration failed: FileNotFoundError" in result.output
    assert "Traceback" not in result.output


def test_migrate_does_not_leak_the_database_url(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Port 1 is never a PostgreSQL server, so the connection fails fast.
    monkeypatch.setenv("MLCOST_DATABASE_URL", "postgresql://user:hunter2@127.0.0.1:1/db")
    result = runner.invoke(app, ["migrate"])
    assert result.exit_code == 2
    assert "hunter2" not in result.output
