# SPDX-License-Identifier: AGPL-3.0-or-later
"""Spotify playlist reading (track listings only; no audio features)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from selecta.config import Secrets

__all__ = [
    "PlaylistReader",
    "SpotifyError",
    "SpotifyTrack",
    "is_spotify_ref",
    "is_spotify_url",
    "read_playlist_tracks",
]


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
        raise SpotifyError("spotipy not installed. Install the extra: selecta[spotify]") from exc

    token = _user_access_token(secrets)
    if token is not None:
        client = spotipy.Spotify(auth=token, retries=5, backoff_factor=0.8)
    else:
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
                track = item.get("track") or item.get("item") or {}
                artists = track.get("artists") or []
                name = track.get("name")
                if not name or not artists:
                    continue
                external_ids = track.get("external_ids") or {}
                tracks.append(
                    SpotifyTrack(
                        artist=artists[0].get("name", ""),
                        title=name,
                        uri=track.get("uri"),
                        isrc=external_ids.get("isrc"),
                    )
                )
            results = client.next(results) if results.get("next") else None
    except Exception as exc:
        # Spotify now requires user auth for playlist reads on newer dev-mode
        # apps; polling is best-effort (sockseek expands playlists itself), so
        # any API failure must degrade to a skip, never a crash.
        raise SpotifyError(f"Spotify API error for {url}: {exc}") from exc
    return tracks
