"""Typer entry point for the ``selecta`` CLI.

Phase 0 ships a runnable stub: ``--help`` and ``version`` work so packaging is
verifiable. The real subcommands (sync/analyze/tag/dedup/status/run/init/doctor,
PRD §8) are wired in later phases over the module layer.
"""

from __future__ import annotations

import typer

from selecta import APP_NAME, __version__

app = typer.Typer(
    name=APP_NAME,
    help=f"{APP_NAME} — automate a DJ music pipeline: sync → library → analyze → tag.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _main() -> None:
    """Root callback. Global flags (--config/--dry-run/--verbose) land in Phase 7."""


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(f"{APP_NAME} {__version__}")


if __name__ == "__main__":
    app()
