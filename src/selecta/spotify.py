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


def read_playlist_tracks(url: str, secrets: Secrets) -> list[SpotifyTrack]:  # pragma: no cover
    """Read a playlist's tracks via spotipy (client-credentials flow).

    Requires ``SPOTIFY_CLIENT_ID`` / ``SPOTIFY_CLIENT_SECRET`` in ``.env`` and
    the ``selecta[spotify]`` extra installed.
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

    client = spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(
            client_id=secrets.spotify_client_id,
            client_secret=secrets.spotify_client_secret,
        )
    )
    tracks: list[SpotifyTrack] = []
    try:
        results = client.playlist_items(url, additional_types=("track",))
        while results is not None:
            for item in results.get("items", []):
                track = item.get("track") or {}
                artists = track.get("artists") or []
                name = track.get("name")
                if not name or not artists:
                    continue
                tracks.append(
                    SpotifyTrack(
                        artist=artists[0].get("name", ""), title=name, uri=track.get("uri")
                    )
                )
            results = client.next(results) if results.get("next") else None
    except Exception as exc:
        # Spotify now requires user auth for playlist reads on newer dev-mode
        # apps; polling is best-effort (sockseek expands playlists itself), so
        # any API failure must degrade to a skip, never a crash.
        raise SpotifyError(f"Spotify API error for {url}: {exc}") from exc
    return tracks
