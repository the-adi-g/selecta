# SPDX-License-Identifier: AGPL-3.0-or-later
"""Interactive first-run setup for the ``init`` command."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import get_args

import yaml

from selecta import APP_NAME
from selecta.config import AppPaths, AudioFormat, KeyBackend, ScheduleMode, Settings

__all__ = ["WizardIO", "run_wizard", "write_env"]

# The accepted answers, read straight off the config Literals so the wizard can
# never drift from what Settings will validate.
_AUDIO_FORMATS: tuple[str, ...] = get_args(AudioFormat)
_KEY_BACKENDS: tuple[str, ...] = get_args(KeyBackend)
_SCHEDULE_MODES: tuple[str, ...] = get_args(ScheduleMode)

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


def _ask_choice(io: WizardIO, prompt: str, choices: tuple[str, ...], default: str) -> str:
    """Ask until the answer is one of ``choices``.

    Without this a typo ("falc") sailed through to Settings.model_validate and
    surfaced as a raw pydantic traceback at the end of setup, with every earlier
    answer already lost.
    """
    while True:
        answer = io.ask(prompt, default).strip().lower()
        if answer in choices:
            return answer
        io.say(f"     '{answer}' isn't one of: {', '.join(choices)}. Try again.")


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
        f"Welcome to {APP_NAME} — it turns Spotify playlists (or loose track names) into\n"
        "downloaded, analyzed, and tagged files ready for rekordbox.\n"
        "This wizard sets up three files; you can edit them any time.\n"
    )

    io.say("1/3  Library — where your organized music collection will live.")
    library_path = io.ask("Library path", str(paths.data_dir / "library"))
    name_format = io.ask("Filename layout (tokens: {artist} {title} {album})", "{artist} - {title}")
    transcode = io.confirm(
        "Transcode WAV/AIFF → FLAC on import? (neither holds tags reliably)", True
    )

    io.say("\n2/3  Analysis — what to compute for each track.")
    preferred_format = _ask_choice(
        io, "Preferred format", _AUDIO_FORMATS, "flac"
    )
    key_backend = _ask_choice(
        io, "Key backend (keyfinder = best; essentia = no extra install)",
        _KEY_BACKENDS, "keyfinder",
    )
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
    schedule_mode = _ask_choice(
        io, "Run mode (manual = you run it; timer = scheduled)", _SCHEDULE_MODES, "manual"
    )

    settings = Settings.model_validate(
        {
            "library": {
                "path": library_path,
                "name_format": name_format,
                "transcode_to_flac": transcode,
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
    write_env(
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


def _yaml_scalar(value: object) -> str:
    """Render one value as a YAML scalar.

    The template below is hand-written so it can carry explanatory comments,
    which means user answers are interpolated into it — and a library path
    containing a quote or a colon would otherwise produce a settings.yaml that
    no longer parses. safe_dump does the quoting and escaping properly.
    """
    return yaml.safe_dump(value, default_flow_style=True).strip().removesuffix("...").strip()


def _write_settings(path: Path, s: Settings) -> None:
    """Write a self-documenting settings.yaml with the user's chosen values."""
    env_prefix = APP_NAME.upper()
    text = f"""\
# {APP_NAME} settings — edit any time. Precedence:
#   overrides > {env_prefix}_* env vars > this file > built-in defaults.
# Secrets live in .env, never here.

library:
  path: {_yaml_scalar(str(s.library.path))}          # root of your organized library
  # name_format tokens: {{artist}} {{title}} {{album}}; a "/" makes subdirs
  name_format: {_yaml_scalar(s.library.name_format)}
  # .wav has no tag container; the .aiff DJ tools emit often has a broken one
  transcode_to_flac: {str(s.library.transcode_to_flac).lower()}

sync:
  preferred_format: {_yaml_scalar(s.sync.preferred_format)}
  min_bitrate_kbps: {s.sync.min_bitrate_kbps}
  sldl_release: null            # null = use the pinned default
  # >>> Extra sldl configuration goes here <<<
  # Any flag {APP_NAME} doesn't surface can be passed straight through to sldl,
  # e.g.  extra_args: ["--desperate", "--fast-search"]
  extra_args: []

analysis:
  bpm: true
  key: true
  energy: true
  genre: true
  mood: true
  key_backend: {_yaml_scalar(s.analysis.key_backend)}     # keyfinder | essentia
  analyzer_version: {_yaml_scalar(s.analysis.analyzer_version)}   # bump to force re-analysis

schedule:
  mode: {_yaml_scalar(s.schedule.mode)}              # manual | timer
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
            f"# Sources {APP_NAME} polls every run. "
            f"Manage with `{APP_NAME} add <url|query>`.\n"
            "entries: []\n",
            encoding="utf-8",
        )


def _read_env(path: Path) -> dict[str, str]:
    """Parse an existing .env, unwrapping the quoting :func:`write_env` applies."""
    existing: dict[str, str] = {}
    if not path.exists():
        return existing
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, _, raw = line.partition("=")
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1].replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
        existing[key.strip()] = value
    return existing


def _env_value(value: str) -> str:
    """Quote a secret if it contains anything a dotenv reader would misread.

    Passwords are arbitrary text: a '#' starts a comment, leading or trailing
    spaces get eaten, and a newline would split the value across two entries.
    """
    if value and not any(ch in value for ch in ' \t"#\'\\\n\r') :
        return value
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")
    )
    return f'"{escaped}"'


def write_env(path: Path, values: dict[str, str]) -> None:
    """Merge secrets into .env: keep keys the wizard doesn't manage (e.g.
    SPOTIFY_REFRESH_TOKEN), and never clobber an existing value with a blank
    answer."""
    existing = _read_env(path)
    for key, value in values.items():
        if value or key not in existing:
            existing[key] = value
    header = f"# {APP_NAME} secrets — never commit. Never pass these as CLI flags.\n"
    body = "\n".join(f"{key}={_env_value(value)}" for key, value in existing.items())
    path.write_text(header + body + "\n", encoding="utf-8")
    os.chmod(path, 0o600)  # secrets must not be world-readable
