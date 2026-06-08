# SPDX-License-Identifier: AGPL-3.0-or-later
"""Interactive first-run setup for ``selecta init`` (PRD §8, §12).

Generates the three config layers — ``settings.yaml``, ``watchlist.yaml``,
``.env`` — from the user's answers. The prompting functions are injected so the
file-writing logic is unit-testable with scripted input, and so secrets are
collected via a no-echo prompt and written only to a ``0600`` ``.env`` (never
to YAML, never to the terminal).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import yaml

from selecta.config import AppPaths, Settings

__all__ = ["WizardIO", "run_wizard"]

Ask = Callable[[str, str], str]  # (prompt, default) -> answer
AskSecret = Callable[[str], str]  # (prompt) -> secret
Confirm = Callable[[str, bool], bool]  # (prompt, default) -> bool


class WizardIO:
    """Bundle of injected prompt callables (defaults bind to Typer at the CLI)."""

    def __init__(self, ask: Ask, ask_secret: AskSecret, confirm: Confirm) -> None:
        self.ask = ask
        self.ask_secret = ask_secret
        self.confirm = confirm


def run_wizard(paths: AppPaths, io: WizardIO) -> Settings:
    """Drive the interactive setup and write all three config files.

    Returns the validated :class:`Settings` that were written.
    """
    paths.config_dir.mkdir(parents=True, exist_ok=True)

    library_path = io.ask("Library path", str(paths.data_dir / "library"))
    preferred_format = io.ask("Preferred format (flac/mp3)", "flac")
    name_format = io.ask("Filename layout", "{artist} - {title}")
    transcode = io.confirm("Transcode WAV → FLAC on ingest?", True)
    key_backend = io.ask("Key backend (keyfinder/essentia)", "keyfinder")
    schedule_mode = io.ask("Run mode (manual/timer)", "manual")

    settings = Settings.model_validate(
        {
            "library": {
                "path": library_path,
                "name_format": name_format,
                "transcode_wav_to_flac": transcode,
            },
            "sync": {"preferred_format": preferred_format},
            "analysis": {"key_backend": key_backend},
            "schedule": {"mode": schedule_mode},
        }
    )
    _write_settings(paths.settings_file, settings)
    _write_empty_watchlist(paths.watchlist_file)

    # Secrets — collected without echo, written to a private .env.
    slsk_user = io.ask("Soulseek username", "")
    slsk_pass = io.ask_secret("Soulseek password") if slsk_user else ""
    spotify_id = spotify_secret = ""
    if io.confirm("Configure Spotify playlist reading?", False):
        spotify_id = io.ask("Spotify client ID", "")
        spotify_secret = io.ask_secret("Spotify client secret")
    _write_env(
        paths.env_file,
        {
            "SLSK_USER": slsk_user,
            "SLSK_PASS": slsk_pass,
            "SPOTIFY_CLIENT_ID": spotify_id,
            "SPOTIFY_CLIENT_SECRET": spotify_secret,
        },
    )
    return settings


def _write_settings(path: Path, settings: Settings) -> None:
    payload = settings.model_dump(mode="json")
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _write_empty_watchlist(path: Path) -> None:
    if not path.exists():
        path.write_text(yaml.safe_dump({"entries": []}, sort_keys=False), encoding="utf-8")


def _write_env(path: Path, values: dict[str, str]) -> None:
    lines = [f"{key}={value}" for key, value in values.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)  # secrets must not be world-readable
