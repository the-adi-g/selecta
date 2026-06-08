"""Phase 0 smoke tests: the package imports and the CLI is runnable."""

from __future__ import annotations

from typer.testing import CliRunner

from selecta import APP_NAME, __version__
from selecta.cli import app

runner = CliRunner()


def test_app_name_derives_to_selecta() -> None:
    # APP_NAME is read from package metadata, but for v1 it resolves to "selecta".
    assert APP_NAME == "selecta"


def test_help_runs_and_mentions_app_name() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert APP_NAME in result.output


def test_version_command_prints_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert __version__ in result.output
