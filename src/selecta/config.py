# SPDX-License-Identifier: AGPL-3.0-or-later
"""Layered configuration for selecta (PRD §4.1).

Precedence, lowest to highest:

1. **Baked-in defaults** — the field defaults on the pydantic models below.
2. **``settings.yaml``** — global app preferences (user-edited).
3. **Environment variables** — ``SELECTA_<SECTION>__<FIELD>`` (prefix derived
   from :data:`~selecta.APP_NAME`), for headless/CI overrides.
4. **Explicit ``overrides``** — passed by the caller (e.g. CLI flags).

Credentials are deliberately *not* part of this graph. They load separately
from ``.env`` / the OS keyring into :class:`Secrets`, so a secret can never
hide in a committed YAML file (golden rule #4).

The watchlist (the set of Spotify playlists / loose queries) lives in its own
``watchlist.yaml`` and loads into :class:`Watchlist`.

All filesystem locations derive from :data:`~selecta.APP_NAME` via
:class:`AppPaths`, so renaming the project never leaves a stray path literal.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from selecta import APP_NAME

__all__ = [
    "AnalysisSettings",
    "AppPaths",
    "ConfigError",
    "LibrarySettings",
    "ScheduleSettings",
    "Secrets",
    "Settings",
    "SyncSettings",
    "Watchlist",
    "WatchlistEntry",
    "load_secrets",
    "load_settings",
    "load_watchlist",
    "resolve_paths",
]

SETTINGS_FILENAME = "settings.yaml"
WATCHLIST_FILENAME = "watchlist.yaml"
ENV_FILENAME = ".env"

# Env-var prefix and override knobs derive from the app name — no literal "SELECTA".
_ENV_PREFIX = APP_NAME.upper()
_ENV_NESTED_SEP = "__"


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or fails validation."""


# --------------------------------------------------------------------------- #
# Settings sub-models (the user-editable, non-secret config graph)
# --------------------------------------------------------------------------- #

AudioFormat = Literal["flac", "mp3", "m4a", "ogg", "wav", "any"]
KeyBackend = Literal["keyfinder", "essentia"]
ScheduleMode = Literal["manual", "timer"]


def _default_fallback_formats() -> list[AudioFormat]:
    return ["flac", "mp3"]


class _Strict(BaseModel):
    """Base for config models: reject unknown keys so typos surface loudly."""

    model_config = ConfigDict(extra="forbid")


class LibrarySettings(_Strict):
    """Where the canonical library lives and how files are laid out."""

    path: Path = Field(..., description="Root of the canonical library (required).")
    name_format: str = Field(
        "{artist} - {title}",
        description="Filename/layout template; supports {artist} {title} {album} {key} {bpm}.",
    )
    transcode_wav_to_flac: bool = Field(
        True,
        description=".wav has no tag container; transcode to FLAC on ingest so tags can be set.",
    )


class SyncSettings(_Strict):
    """Soulseek-download (sldl) preferences."""

    preferred_format: AudioFormat = "flac"
    fallback_formats: list[AudioFormat] = Field(default_factory=_default_fallback_formats)
    min_bitrate_kbps: int = Field(320, ge=0)
    sldl_release: str | None = Field(
        None,
        description="Override the pinned sldl release tag; None uses the build-time default.",
    )
    extra_args: list[str] = Field(
        default_factory=list,
        description="Raw passthrough flags appended to the sldl invocation (highest precedence).",
    )


class AnalysisSettings(_Strict):
    """Which features to compute and which key backend to use."""

    bpm: bool = True
    key: bool = True
    energy: bool = True
    genre: bool = True
    mood: bool = True
    key_backend: KeyBackend = "keyfinder"
    analyzer_version: str = Field(
        "1",
        description="Bump to force re-analysis; rows with an older version are recomputed.",
    )


class ScheduleSettings(_Strict):
    """Headless run cadence (consumed by the systemd/launchd units)."""

    mode: ScheduleMode = "manual"
    interval_minutes: int = Field(360, gt=0)


class TaggingSettings(_Strict):
    """Controlled-vocabulary overrides for genre/mood (PRD §7).

    Each maps a *lower-cased* raw model label to a DJ-friendly label. These
    merge over the built-in defaults in :mod:`selecta.tag`, so users refine the
    vocabulary without re-listing everything.
    """

    genre_vocab: dict[str, str] = Field(default_factory=dict)
    mood_vocab: dict[str, str] = Field(default_factory=dict)


class AgentSettings(_Strict):
    """Optional LLM front-end for fuzzy ingest resolution (v0.2, PRD §15.5).

    Off by default and **provider-neutral**: it speaks the OpenAI-compatible
    ``/chat/completions`` wire format, so any provider or local runtime works by
    pointing ``base_url`` at it (OpenAI, OpenRouter, Groq, Together, a local
    Ollama/LM Studio, vLLM, …). The deterministic parser is always the fallback,
    so the pipeline works with the agent disabled.
    """

    enabled: bool = False
    base_url: str = Field(
        "https://api.openai.com/v1",
        description="OpenAI-compatible API base. e.g. http://localhost:11434/v1 for Ollama.",
    )
    model: str = Field("gpt-4o-mini", description="Model name as your provider expects it.")


class Settings(_Strict):
    """The full non-secret settings graph (defaults are DJ-friendly)."""

    library: LibrarySettings
    sync: SyncSettings = Field(default_factory=SyncSettings)
    analysis: AnalysisSettings = Field(default_factory=AnalysisSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    tagging: TaggingSettings = Field(default_factory=TaggingSettings)
    agent: AgentSettings = Field(default_factory=AgentSettings)


# --------------------------------------------------------------------------- #
# Watchlist (its own file)
# --------------------------------------------------------------------------- #


class WatchlistEntry(_Strict):
    """One Spotify playlist URL or loose search query to keep filling."""

    source: str = Field(..., description="Spotify playlist URL or a loose 'artist - title' query.")
    name: str | None = None
    crate: str | None = Field(None, description="Optional rekordbox crate/grouping name.")
    overrides: dict[str, Any] = Field(
        default_factory=dict,
        description="Per-source overrides (e.g. preferred_format) merged over sync settings.",
    )


class Watchlist(_Strict):
    """The persisted set of sources polled on every run (PRD §15.1)."""

    entries: list[WatchlistEntry] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Secrets (.env / keyring only — never YAML, never logged)
# --------------------------------------------------------------------------- #


class Secrets(BaseSettings):
    """Credentials, loaded from environment / ``.env`` only (PRD §12).

    Variable names follow external conventions (``SLSK_USER`` etc.) and are
    intentionally *not* namespaced under :data:`~selecta.APP_NAME` — they match
    what sldl and Spotify tooling already expect.
    """

    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    slsk_user: str | None = None
    slsk_pass: str | None = None
    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None
    # v0.2 on-the-go ingestion (PRD §15.6) — declared now so .env.example is complete.
    telegram_bot_token: str | None = None
    telegram_allowed_chat_ids: str | None = None
    # Optional LLM agent (PRD §15.5); only used when settings.agent.enabled.
    # Generic key for any OpenAI-compatible provider (blank for keyless local LLMs).
    llm_api_key: str | None = None


# --------------------------------------------------------------------------- #
# Filesystem locations — all derived from APP_NAME
# --------------------------------------------------------------------------- #


def _xdg_dir(env_var: str, fallback: Path) -> Path:
    raw = os.environ.get(env_var)
    base = Path(raw) if raw else fallback
    return base / APP_NAME


def default_config_dir() -> Path:
    """Per-user config directory, named after the app (XDG on Linux)."""
    home = Path.home()
    if os.uname().sysname == "Darwin":  # macOS
        return home / "Library" / "Application Support" / APP_NAME
    return _xdg_dir("XDG_CONFIG_HOME", home / ".config")


def default_data_dir() -> Path:
    """Per-user data directory (db, downloaded binary, model cache, logs)."""
    home = Path.home()
    if os.uname().sysname == "Darwin":
        return home / "Library" / "Application Support" / APP_NAME
    return _xdg_dir("XDG_DATA_HOME", home / ".local" / "share")


@dataclass(frozen=True)
class AppPaths:
    """Resolved locations for one invocation. Everything hangs off these two dirs."""

    config_dir: Path
    data_dir: Path

    @property
    def settings_file(self) -> Path:
        return self.config_dir / SETTINGS_FILENAME

    @property
    def watchlist_file(self) -> Path:
        return self.config_dir / WATCHLIST_FILENAME

    @property
    def env_file(self) -> Path:
        return self.config_dir / ENV_FILENAME

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pipeline.db"

    @property
    def bin_dir(self) -> Path:
        return self.data_dir / "bin"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def log_file(self) -> Path:
        return self.data_dir / "logs" / f"{APP_NAME}.log"


def resolve_paths(config_dir: Path | None = None, data_dir: Path | None = None) -> AppPaths:
    """Resolve config/data dirs: explicit arg > ``SELECTA_*_DIR`` env > XDG default."""
    cfg = (
        config_dir
        or _env_path(f"{_ENV_PREFIX}_CONFIG_DIR")
        or default_config_dir()
    )
    data = (
        data_dir
        or _env_path(f"{_ENV_PREFIX}_DATA_DIR")
        or default_data_dir()
    )
    return AppPaths(config_dir=cfg.expanduser(), data_dir=data.expanduser())


def _env_path(var: str) -> Path | None:
    raw = os.environ.get(var)
    return Path(raw) if raw else None


# --------------------------------------------------------------------------- #
# Loaders
# --------------------------------------------------------------------------- #


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        kind = type(loaded).__name__
        raise ConfigError(f"{path} must contain a mapping at the top level, got {kind}.")
    return loaded


def _deep_merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``over`` onto ``base`` (override wins; dicts merge)."""
    out: dict[str, Any] = dict(base)
    for key, value in over.items():
        existing = out.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            out[key] = _deep_merge(existing, value)
        else:
            out[key] = value
    return out


def _env_overrides(env: Mapping[str, str]) -> dict[str, Any]:
    """Parse ``SELECTA_SECTION__FIELD=value`` vars into a nested dict.

    Only scalar overrides are supported (env can't express lists cleanly);
    structured config belongs in the YAML file.
    """
    prefix = f"{_ENV_PREFIX}_"
    out: dict[str, Any] = {}
    for raw_key, raw_val in env.items():
        if not raw_key.startswith(prefix):
            continue
        # Skip the path-redirect vars; they steer file location, not content.
        if raw_key in (f"{_ENV_PREFIX}_CONFIG_DIR", f"{_ENV_PREFIX}_DATA_DIR"):
            continue
        segments = raw_key[len(prefix) :].lower().split(_ENV_NESTED_SEP)
        cursor: MutableMapping[str, Any] = out
        for seg in segments[:-1]:
            nxt = cursor.setdefault(seg, {})
            if not isinstance(nxt, dict):  # collision; let validation surface it later
                nxt = {}
                cursor[seg] = nxt
            cursor = nxt
        cursor[segments[-1]] = raw_val
    return out


def load_settings(
    config_dir: Path,
    *,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> Settings:
    """Load :class:`Settings` with full layering (defaults < yaml < env < overrides)."""
    env = os.environ if env is None else env
    data = _read_yaml(config_dir / SETTINGS_FILENAME)
    data = _deep_merge(data, _env_overrides(env))
    if overrides:
        data = _deep_merge(data, overrides)
    try:
        return Settings.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(SETTINGS_FILENAME, exc)) from exc


def load_watchlist(config_dir: Path) -> Watchlist:
    """Load :class:`Watchlist` from ``watchlist.yaml`` (empty if absent)."""
    data = _read_yaml(config_dir / WATCHLIST_FILENAME)
    try:
        return Watchlist.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(WATCHLIST_FILENAME, exc)) from exc


def add_watchlist_entry(config_dir: Path, entry: WatchlistEntry) -> Watchlist:
    """Append ``entry`` to ``watchlist.yaml`` (creating it) and return the result.

    Idempotent on ``source``: re-adding the same source updates it in place
    rather than creating a duplicate.
    """
    watchlist = load_watchlist(config_dir)
    others = [e for e in watchlist.entries if e.source != entry.source]
    watchlist = Watchlist(entries=[*others, entry])
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = watchlist.model_dump(exclude_defaults=True)
    (config_dir / WATCHLIST_FILENAME).write_text(
        yaml.safe_dump(payload, sort_keys=False), encoding="utf-8"
    )
    return watchlist


def load_secrets(env_file: Path | None = None) -> Secrets:
    """Load :class:`Secrets` from the environment, optionally seeded by an ``.env`` file."""
    if env_file is not None and env_file.exists():
        return Secrets(_env_file=env_file)
    return Secrets()


def _format_validation_error(source: str, exc: ValidationError) -> str:
    lines = [f"Invalid configuration in {source}:"]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "(root)"
        lines.append(f"  - {loc}: {err['msg']}")
    return "\n".join(lines)
