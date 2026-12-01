# SPDX-License-Identifier: AGPL-3.0-or-later
"""The logic behind the browser setup flow.

Pure functions over the config files: the HTTP layer and the page sit on top.
Every :class:`SetupError` message is shown verbatim to non-coders, so it says
what to do next in plain words.
"""

from __future__ import annotations

import base64
import secrets
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

from selecta import APP_NAME
from selecta.config import AppPaths, ConfigError, Settings, load_secrets, load_settings
from selecta.config import load_watchlist as _load_watchlist
from selecta.db import Database, TrackStatus
from selecta.sources import SourceError, add_source
from selecta.spotify import SpotifyAPI, SpotifyError, is_playlist_ref
from selecta.spotify_auth import REDIRECT_URI
from selecta.wizard import remove_env_keys, write_env, write_settings

__all__ = [
    "SetupError",
    "SetupStatus",
    "SetupStep",
    "add_playlist",
    "default_library_dir",
    "explain_spotify_error",
    "generate_soulseek_credentials",
    "save_library",
    "save_soulseek",
    "save_spotify_app",
    "setup_status",
    "spotify_token_status",
    "store_spotify_app",
    "verify_spotify_app",
]

SetupStep = Literal["folder", "soulseek", "spotify_app", "spotify_login", "playlist", "done"]

_TOKEN_URL = "https://accounts.spotify.com/api/token"
PostStatus = Callable[[str, bytes, dict[str, str]], int]


class SetupError(ValueError):
    """A setup request that cannot be honoured; the message is user-facing copy."""


@dataclass(frozen=True)
class SetupStatus:
    step: SetupStep
    library_path: str | None
    library_locked: bool
    soulseek_user: str | None
    playlists: int

    @property
    def configured(self) -> bool:
        return self.step == "done"


def _library_locked(paths: AppPaths) -> bool:
    if not paths.db_path.exists():
        return False
    db = Database.open(paths.db_path)
    try:
        counts = db.status_counts()
    finally:
        db.close()
    return counts[TrackStatus.DOWNLOADED.value] + counts[TrackStatus.READY.value] > 0


def setup_status(paths: AppPaths) -> SetupStatus:
    """Report the first missing setup item, in the order the page asks for them."""
    secrets_ = load_secrets(paths.env_file)
    try:
        playlists = len(_load_watchlist(paths.config_dir).entries)
    except ConfigError:
        playlists = 0
    library_path: str | None = None
    if paths.settings_file.exists():
        try:
            library_path = str(load_settings(paths.config_dir, env={}).library.path)
        except ConfigError:
            library_path = None

    step: SetupStep
    if library_path is None:
        step = "folder"
    elif not (secrets_.slsk_user and secrets_.slsk_pass):
        step = "soulseek"
    elif not (secrets_.spotify_client_id and secrets_.spotify_client_secret):
        step = "spotify_app"
    elif not secrets_.spotify_refresh_token:
        step = "spotify_login"
    elif playlists < 1:
        step = "playlist"
    else:
        step = "done"
    return SetupStatus(
        step=step,
        library_path=library_path,
        library_locked=_library_locked(paths),
        soulseek_user=secrets_.slsk_user or None,
        playlists=playlists,
    )


def default_library_dir() -> Path:
    return Path.home() / "Music" / APP_NAME


def _check_writable(folder: Path) -> None:
    message = f"{APP_NAME} can't write to that folder. Pick another one."
    probe = folder / f".{APP_NAME}-write-test"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise SetupError(message) from exc


def save_library(paths: AppPaths, folder: Path) -> None:
    """Choose the library folder, keeping any other settings already saved."""
    folder = Path(str(folder).strip()).expanduser()
    if not folder.is_absolute():
        # Relative to what? The app's working folder, which is wherever the
        # zip was unpacked: never where the user meant.
        raise SetupError(f"Type the full folder path, for example {default_library_dir()}.")
    status = setup_status(paths)
    if status.library_locked and (
        status.library_path is None
        or Path(status.library_path).expanduser().resolve() != folder.resolve()
    ):
        raise SetupError("Moving your library isn't supported yet.")
    _check_writable(folder)
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    try:
        current = load_settings(paths.config_dir, env={}) if paths.settings_file.exists() else None
    except ConfigError as exc:
        raise SetupError(
            f"Your {APP_NAME} settings file is damaged ({paths.settings_file}). "
            "Fix or delete it, then try again."
        ) from exc
    if current is None:
        settings = Settings.model_validate({"library": {"path": str(folder)}})
    else:
        settings = current.model_copy(
            update={"library": current.library.model_copy(update={"path": folder})}
        )
    write_settings(paths.settings_file, settings)
    if not paths.watchlist_file.exists():
        paths.watchlist_file.write_text(
            f"# Sources {APP_NAME} polls every run.\nentries: []\n", encoding="utf-8"
        )


def generate_soulseek_credentials() -> tuple[str, str]:
    """A fresh account name and password; Soulseek creates accounts on first login."""
    return f"{APP_NAME}-{secrets.token_hex(4)}", secrets.token_urlsafe(18)


def save_soulseek(paths: AppPaths, user: str, password: str) -> None:
    user, password = user.strip(), password.strip()
    if not user or not password:
        raise SetupError("Enter both a Soulseek username and a password.")
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    write_env(paths.env_file, {"SLSK_USER": user, "SLSK_PASS": password})


def spotify_token_status(url: str, body: bytes, headers: dict[str, str]) -> int:
    """POST to ``url`` and return the HTTP status. Network failures raise OSError."""
    request = urllib.request.Request(url, data=body, headers=headers)  # noqa: S310 - fixed https
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code


def verify_spotify_app(
    client_id: str, client_secret: str, *, post: PostStatus = spotify_token_status
) -> None:
    """Check the pair with a client-credentials request (no user login needed)."""
    client_id, client_secret = client_id.strip(), client_secret.strip()
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    headers = {
        "Authorization": f"Basic {basic}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    body = urlencode({"grant_type": "client_credentials"}).encode()
    try:
        status = post(_TOKEN_URL, body, headers)
    except OSError as exc:  # URLError is an OSError
        raise SetupError(
            "Couldn't reach Spotify. Check your internet connection and try again."
        ) from exc
    if status == 429:
        raise SetupError("Spotify is busy right now. Wait a minute and try again.")
    if status >= 500:
        raise SetupError("Couldn't reach Spotify. Check your internet connection and try again.")
    if status != 200:
        raise SetupError(
            "That Client ID and secret don't work together. "
            "Check you copied the whole secret (click *View client secret* again)."
        )


def save_spotify_app(
    paths: AppPaths, client_id: str, client_secret: str, *, post: PostStatus = spotify_token_status
) -> bool:
    """Verify the pair with Spotify, then store it in .env.

    Returns True when the user must log in to Spotify (again); see
    :func:`store_spotify_app`.
    """
    client_id, client_secret = client_id.strip(), client_secret.strip()
    verify_spotify_app(client_id, client_secret, post=post)
    return store_spotify_app(paths, client_id, client_secret)


def store_spotify_app(paths: AppPaths, client_id: str, client_secret: str) -> bool:
    """Store an already verified pair in .env; True when a Spotify login is needed.

    A login belongs to the app it was made with, so switching to another app
    (a new Client ID) forgets the old login instead of letting setup skip it.
    """
    client_id, client_secret = client_id.strip(), client_secret.strip()
    previous = load_secrets(paths.env_file).spotify_client_id
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    write_env(
        paths.env_file,
        {"SPOTIFY_CLIENT_ID": client_id, "SPOTIFY_CLIENT_SECRET": client_secret},
    )
    if previous != client_id:
        remove_env_keys(paths.env_file, ["SPOTIFY_REFRESH_TOKEN"])
    return not load_secrets(paths.env_file).spotify_refresh_token


def explain_spotify_error(text: str) -> str:
    """Turn a raw Spotify failure into a fix a non-coder can follow."""
    lowered = text.lower()
    if "redirect" in lowered:
        return (
            f"In your Spotify app's settings, the Redirect URI must be exactly {REDIRECT_URI} "
            "(http, not https, no trailing slash)."
        )
    if "not registered" in lowered or "user management" in lowered:
        return (
            "Add your Spotify account's email under User Management in your app's settings, "
            "then try again."
        )
    if "premium" in lowered:
        return "Spotify requires the owner of the developer app to have Spotify Premium."
    return f"Spotify login didn't finish: {text}"


def add_playlist(paths: AppPaths, url: str, spotify: SpotifyAPI) -> int:
    """Read the playlist (proving access), then watch it. Returns the track count."""
    cleaned = url.strip()
    if not is_playlist_ref(cleaned):
        raise SetupError("That doesn't look like a Spotify playlist link. Paste the link again.")
    cleaned = cleaned.split("?", 1)[0].split("#", 1)[0]
    try:
        playlist = spotify.playlist(cleaned)
    except SpotifyError as exc:
        explained = explain_spotify_error(str(exc))
        if explained.startswith("Spotify login didn't finish"):
            explained = (
                "Couldn't read that playlist. "
                "Check the link, and that the playlist is public or yours."
            )
        raise SetupError(explained) from exc
    try:
        add_source(paths.config_dir, cleaned, playlist.name)
    except SourceError as exc:
        raise SetupError(str(exc)) from exc
    return len(playlist.tracks)
