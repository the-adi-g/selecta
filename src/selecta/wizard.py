# SPDX-License-Identifier: AGPL-3.0-or-later
"""Interactive first-run setup for ``selecta init`` (PRD §8, §12).

Generates the three config layers — ``settings.yaml``, ``watchlist.yaml``,
``.env`` — from the user's answers, with friendly explanations along the way.
The prompting/printing functions are injected so the file-writing logic is
unit-testable with scripted input, and so secrets are collected via a no-echo
prompt and written only to a ``0600`` ``.env`` (never YAML, never the terminal).

The generated ``settings.yaml`` is **self-documenting** — it carries inline
comments (including where to add extra sldl flags) so the user can refine it
later without reading the docs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import yaml

from selecta.config import AppPaths, Settings

__all__ = ["WizardIO", "run_wizard"]

Ask = Callable[[str, str], str]  # (prompt, default) -> answer
AskSecret = Callable[[str], str]  # (prompt) -> secret
Confirm = Callable[[str, bool], bool]  # (prompt, default) -> bool
Say = Callable[[str], None]  # (message) -> None  (explanatory output)


class WizardIO:
    """Bundle of injected prompt/printer callables (bound to Typer at the CLI)."""

    def __init__(
        self, ask: Ask, ask_secret: AskSecret, confirm: Confirm, say: Say | None = None
    ) -> None:
        self.ask = ask
        self.ask_secret = ask_secret
        self.confirm = confirm
        self.say = say or (lambda _message: None)


def run_wizard(
    paths: AppPaths,
    io: WizardIO,
    *,
    which: Callable[[str], str | None] = shutil.which,
    install_keyfinder: Callable[[], bool] | None = None,
) -> Settings:
    """Drive the interactive setup and write all three config files.

    Returns the validated :class:`Settings` that were written. ``which`` and
    ``install_keyfinder`` are injectable so tests never probe or mutate the
    host system.
    """
    paths.config_dir.mkdir(parents=True, exist_ok=True)

    io.say(
        "Welcome to selecta — it turns Spotify playlists (or loose track names) into\n"
        "downloaded, analyzed, and tagged files ready for rekordbox.\n"
        "This wizard sets up three files; you can edit them any time.\n"
    )

    io.say("1/3  Library — where your organized music collection will live.")
    library_path = io.ask("Library path", str(paths.data_dir / "library"))
    name_format = io.ask("Filename layout (tokens: {artist} {title} {album})", "{artist} - {title}")
    transcode = io.confirm("Transcode WAV → FLAC on import? (WAV can't hold tags)", True)

    io.say("\n2/3  Analysis — what to compute for each track.")
    preferred_format = io.ask("Preferred format (flac/mp3)", "flac")
    key_backend = io.ask("Key backend (keyfinder = best; essentia = no extra install)", "keyfinder")
    if key_backend == "keyfinder" and which("keyfinder-cli") is None:
        installer = install_keyfinder or _run_install_script
        if io.confirm("keyfinder-cli isn't installed — install it now?", True):
            if not installer():
                io.say(
                    "Install failed — key detection will fall back to Essentia until\n"
                    "scripts/install-keyfinder.sh succeeds."
                )
        else:
            io.say("OK — key detection falls back to Essentia until keyfinder-cli is installed.")
    schedule_mode = io.ask("Run mode (manual = you run it; timer = scheduled)", "manual")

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

    io.say(
        "\n3/3  Credentials — stored only in .env (never committed, never shown).\n"
        "     A dedicated Soulseek account is recommended."
    )
    slsk_user = io.ask("Soulseek username (leave blank to add later)", "")
    slsk_pass = io.ask_secret("Soulseek password") if slsk_user else ""
    spotify_id = spotify_secret = ""
    if io.confirm("Set up Spotify playlist reading now? (optional)", False):
        io.say("     Create an app at https://developer.spotify.com/dashboard for these.")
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


def _run_install_script() -> bool:
    """Run scripts/install-keyfinder.sh if we're in a checkout; False otherwise."""
    for parent in Path(__file__).resolve().parents:
        script = parent / "scripts" / "install-keyfinder.sh"
        if script.exists():
            completed = subprocess.run(["bash", str(script)], check=False)  # noqa: S603
            return completed.returncode == 0
    print(
        "Not running from a checkout — build keyfinder-cli from "
        "https://github.com/EvanPurkhiser/keyfinder-cli (see scripts/install-keyfinder.sh)."
    )
    return False


def _write_settings(path: Path, s: Settings) -> None:
    """Write a self-documenting settings.yaml with the user's chosen values."""
    fallbacks = yaml.safe_dump(s.sync.fallback_formats, default_flow_style=True).strip()
    text = f"""\
# selecta settings — edit any time. Precedence:
#   overrides > SELECTA_* env vars > this file > built-in defaults.
# Secrets live in .env, never here.

library:
  path: "{s.library.path}"          # root of your organized library
  # name_format tokens: {{artist}} {{title}} {{album}} {{key}} {{bpm}}; a "/" makes subdirs
  name_format: "{s.library.name_format}"
  transcode_wav_to_flac: {str(s.library.transcode_wav_to_flac).lower()}   # WAV has no tag container

sync:
  preferred_format: {s.sync.preferred_format}
  fallback_formats: {fallbacks}
  min_bitrate_kbps: {s.sync.min_bitrate_kbps}
  sldl_release: null            # null = use the pinned default
  # >>> Extra sldl configuration goes here <<<
  # Any flag selecta doesn't surface can be passed straight through to sldl,
  # e.g.  extra_args: ["--desperate", "--fast-search"]
  extra_args: []

analysis:
  bpm: true
  key: true
  energy: true
  genre: true
  mood: true
  key_backend: {s.analysis.key_backend}     # keyfinder | essentia
  analyzer_version: "{s.analysis.analyzer_version}"   # bump to force re-analysis

schedule:
  mode: {s.schedule.mode}              # manual | timer
  interval_minutes: {s.schedule.interval_minutes}

tagging:
  # Map raw model labels (lower-cased) to your own DJ vocabulary; merges over defaults.
  genre_vocab: {{}}   # e.g. {{"liquid funk": "DnB"}}
  mood_vocab: {{}}    # e.g. {{"party": "Peak"}}
"""
    path.write_text(text, encoding="utf-8")


def _write_empty_watchlist(path: Path) -> None:
    if not path.exists():
        path.write_text(
            "# Sources selecta polls every run. Manage with `selecta add <url|query>`.\n"
            "entries: []\n",
            encoding="utf-8",
        )


def _write_env(path: Path, values: dict[str, str]) -> None:
    header = "# selecta secrets — never commit. Never pass these as CLI flags.\n"
    body = "\n".join(f"{key}={value}" for key, value in values.items())
    path.write_text(header + body + "\n", encoding="utf-8")
    os.chmod(path, 0o600)  # secrets must not be world-readable
