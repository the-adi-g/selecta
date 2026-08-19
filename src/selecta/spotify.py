# SPDX-License-Identifier: AGPL-3.0-or-later
"""Spotify playlist reading (track listings only; no audio features)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn, Protocol

from selecta import APP_NAME, install_hint
from selecta.config import Secrets

_log = logging.getLogger(__name__)

__all__ = [
    "LIKED_SOURCE",
    "PlaylistReader",
    "SpotifyError",
    "SpotifyTrack",
    "TOP_SOURCE",
    "is_spotify_ref",
    "is_spotify_url",
    "read_liked_tracks",
    "read_playlist_tracks",
    "read_top_tracks",
]

# Pseudo-sources accepted by the `add` command for the user's own listening data.
LIKED_SOURCE = "spotify:liked"
TOP_SOURCE = "spotify:top"

# Raised from two import sites; the extra's name tracks the distribution name.
_SPOTIPY_MISSING = f"spotipy not installed. Install the extra: {install_hint('spotify')}"

# The one-time browser authorization that mints SPOTIFY_REFRESH_TOKEN.
_AUTH_COMMAND = f"{APP_NAME} spotify-auth"


class SpotifyError(RuntimeError):
    """Raised when Spotify reading is misconfigured or fails."""


@dataclass(frozen=True)
class SpotifyTrack:
    artist: str
    title: str
    uri: str | None = None
    isrc: str | None = None


# A reader turns a playlist URL + credentials into its current tracks.
PlaylistReader = Callable[[str, Secrets], list[SpotifyTrack]]


class _UserClient(Protocol):
    """The slice of spotipy's client the user-data feeds actually call.

    Annotating these as ``object`` forced a ``type: ignore`` at every call site;
    naming the four methods lets the type checker do its job instead.
    """

    def next(self, result: dict[str, Any]) -> dict[str, Any] | None: ...
    def current_user_saved_tracks(self, limit: int = ...) -> dict[str, Any]: ...
    def current_user_top_tracks(
        self, limit: int = ..., time_range: str = ...
    ) -> dict[str, Any]: ...


def _track_from_payload(track: Any) -> SpotifyTrack | None:
    """Map one API track object to a SpotifyTrack; None if it isn't usable."""
    track = track or {}
    artists = track.get("artists") or []
    name = track.get("name")
    if not name or not artists:
        return None
    external_ids = track.get("external_ids") or {}
    return SpotifyTrack(
        artist=artists[0].get("name", ""),
        title=name,
        uri=track.get("uri"),
        isrc=external_ids.get("isrc"),
    )


def is_spotify_url(source: str) -> bool:
    """True if ``source`` looks like a Spotify *playlist* link/URI (used by polling)."""
    s = source.strip().lower()
    return "open.spotify.com/playlist/" in s or s.startswith("spotify:playlist:")


def is_spotify_ref(source: str) -> bool:
    """True if ``source`` is any Spotify link/URI (track, album, or playlist)."""
    s = source.strip().lower()
    return "open.spotify.com/" in s or s.startswith("spotify:")


def _user_access_token(secrets: Secrets) -> str | None:  # pragma: no cover - live network
    """Mint a user access token from SPOTIFY_REFRESH_TOKEN, or None if unset.

    Spotify requires *user* authorization for playlist reads on dev-mode apps,
    so the refresh token (from sockseek's one-time browser login) is the only
    reliable way to poll. Failures raise SpotifyError so polling degrades.
    """
    if not secrets.spotify_refresh_token:
        return None
    import base64
    import json
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen

    basic = base64.b64encode(
        f"{secrets.spotify_client_id}:{secrets.spotify_client_secret}".encode()
    ).decode()
    body = urlencode(
        {"grant_type": "refresh_token", "refresh_token": secrets.spotify_refresh_token}
    ).encode()
    request = Request(  # noqa: S310 - fixed https endpoint
        "https://accounts.spotify.com/api/token",
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read())
    except Exception as exc:
        raise SpotifyError(f"Spotify token refresh failed: {exc}") from exc
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise SpotifyError("Spotify token refresh returned no access_token.")
    return token


def read_playlist_tracks(url: str, secrets: Secrets) -> list[SpotifyTrack]:  # pragma: no cover
    """Read a playlist's tracks via spotipy.

    Uses the user token from ``SPOTIFY_REFRESH_TOKEN`` when present (required
    for playlist reads on dev-mode apps since 2025), falling back to the
    client-credentials flow. spotipy's built-in retries honour Retry-After on
    429s, so rate limiting backs off properly.
    """
    if not (secrets.spotify_client_id and secrets.spotify_client_secret):
        raise SpotifyError(
            "Spotify credentials missing. Set SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET in .env."
        )
    try:
        import spotipy
        from spotipy.oauth2 import SpotifyClientCredentials
    except ImportError as exc:
        raise SpotifyError(_SPOTIPY_MISSING) from exc

    token = _user_access_token(secrets)
    if token is not None:
        _log.debug("spotify: using user token (refresh grant)")
        client = spotipy.Spotify(auth=token, retries=5, backoff_factor=0.8)
    else:
        _log.debug("spotify: no refresh token; using client-credentials")
        client = spotipy.Spotify(
            auth_manager=SpotifyClientCredentials(
                client_id=secrets.spotify_client_id,
                client_secret=secrets.spotify_client_secret,
            ),
            retries=5,
            backoff_factor=0.8,
        )
    tracks: list[SpotifyTrack] = []
    try:
        results = client.playlist_items(url)
        while results is not None:
            for item in results.get("items", []):
                # The 2026 API nests the track under "item"; older responses
                # (and cached fixtures) use "track". Accept both.
                parsed = _track_from_payload(item.get("track") or item.get("item"))
                if parsed is not None:
                    tracks.append(parsed)
            results = client.next(results) if results.get("next") else None
    except Exception as exc:
        # Spotify now requires user auth for playlist reads on newer dev-mode
        # apps; polling is best-effort (sockseek expands playlists itself), so
        # any API failure must degrade to a skip, never a crash.
        raise SpotifyError(f"Spotify API error for {url}: {exc}") from exc
    return tracks


def _require_user_client(secrets: Secrets, source: str) -> _UserClient:  # pragma: no cover
    """A spotipy client with *user* auth — liked/top data has no app-only path."""
    try:
        import spotipy
    except ImportError as exc:
        raise SpotifyError(_SPOTIPY_MISSING) from exc
    token = _user_access_token(secrets)
    if token is None:
        raise SpotifyError(
            f"{source} needs a Spotify user login. Run '{_AUTH_COMMAND}' to authorize."
        )
    client: _UserClient = spotipy.Spotify(auth=token, retries=5, backoff_factor=0.8)
    return client


def _raise_for_scope(exc: Exception, source: str, scope: str) -> NoReturn:
    """Map a 403 onto an actionable message; re-raise anything else wrapped."""
    if getattr(exc, "http_status", None) == 403:
        raise SpotifyError(
            f"The Spotify token lacks the '{scope}' scope needed for {source} "
            f"(tokens minted by sockseek don't have it). Run '{_AUTH_COMMAND}' "
            "to re-authorize with all needed scopes."
        ) from exc
    raise SpotifyError(f"Spotify API error for {source}: {exc}") from exc


def _collect_pages(  # pragma: no cover - live network
    client: _UserClient, first: dict[str, Any] | None, into: list[SpotifyTrack]
) -> None:
    """Walk a paginated listing, appending every usable track.

    The 2026 API nests each row under "item"; older responses (and cached
    fixtures) use "track". Accept both.
    """
    results = first
    while results is not None:
        for item in results.get("items", []):
            parsed = _track_from_payload(item.get("track") or item.get("item"))
            if parsed is not None:
                into.append(parsed)
        results = client.next(results) if results.get("next") else None


def read_liked_tracks(source: str, secrets: Secrets) -> list[SpotifyTrack]:  # pragma: no cover
    """The user's Liked Songs (scope: user-library-read), fully paginated."""
    client = _require_user_client(secrets, source)
    tracks: list[SpotifyTrack] = []
    try:
        _collect_pages(client, client.current_user_saved_tracks(limit=50), tracks)
    except SpotifyError:
        raise
    except Exception as exc:
        _raise_for_scope(exc, source, "user-library-read")
    return tracks


def read_top_tracks(source: str, secrets: Secrets) -> list[SpotifyTrack]:  # pragma: no cover
    """The user's top ~50 tracks, medium term (scope: user-top-read)."""
    client = _require_user_client(secrets, source)
    tracks: list[SpotifyTrack] = []
    try:
        results = client.current_user_top_tracks(limit=50, time_range="medium_term")
        for item in (results or {}).get("items", []):
            # Top-tracks items are bare track objects (not nested).
            parsed = _track_from_payload(item)
            if parsed is not None:
                tracks.append(parsed)
    except SpotifyError:
        raise
    except Exception as exc:
        _raise_for_scope(exc, source, "user-top-read")
    return tracks
