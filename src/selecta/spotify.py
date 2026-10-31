# SPDX-License-Identifier: AGPL-3.0-or-later
"""Spotify Web API reads: playlist listings, single tracks, and search.

Spotify is the source of truth for *what* a track is — its id, ISRC, artists,
title, album and length. selecta never asks it for audio features (deprecated
in Nov 2024) and never writes to it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Protocol

from selecta import APP_NAME
from selecta.config import Secrets

_log = logging.getLogger(__name__)

__all__ = [
    "Playlist",
    "SpotifyAPI",
    "SpotifyError",
    "SpotifyTrack",
    "connect",
    "is_playlist_ref",
    "is_track_ref",
    "parse_track",
]

# The one-time browser authorization that mints SPOTIFY_REFRESH_TOKEN.
_AUTH_COMMAND = f"{APP_NAME} spotify-auth"

# open.spotify.com/{kind}/{id} (optionally /intl-xx/) or spotify:{kind}:{id}.
_REF = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?(?P<kind>playlist|track)/(?P<id>[A-Za-z0-9]+)"
    r"|^spotify:(?P<kind2>playlist|track):(?P<id2>[A-Za-z0-9]+))",
    re.IGNORECASE,
)


class SpotifyError(RuntimeError):
    """Spotify reading is misconfigured or failed."""


@dataclass(frozen=True)
class SpotifyTrack:
    spotify_id: str
    artists: tuple[str, ...]
    title: str
    album: str | None = None
    duration_ms: int | None = None
    isrc: str | None = None

    @property
    def artist(self) -> str:
        """The primary artist — what a Soulseek search and the dedup key use."""
        return self.artists[0]

    @property
    def artists_display(self) -> str:
        return ", ".join(self.artists)


@dataclass(frozen=True)
class Playlist:
    name: str | None
    tracks: list[SpotifyTrack]


class SpotifyAPI(Protocol):
    """The three reads selecta makes. Tests substitute a fake."""

    def playlist(self, ref: str) -> Playlist: ...
    def track(self, ref: str) -> SpotifyTrack: ...
    def search(self, query: str) -> SpotifyTrack | None: ...


def _ref(source: str) -> tuple[str, str] | None:
    match = _REF.search(source.strip())
    if match is None:
        return None
    kind = (match.group("kind") or match.group("kind2")).lower()
    return kind, match.group("id") or match.group("id2")


def is_playlist_ref(source: str) -> bool:
    ref = _ref(source)
    return ref is not None and ref[0] == "playlist"


def is_track_ref(source: str) -> bool:
    ref = _ref(source)
    return ref is not None and ref[0] == "track"


def _normalize_isrc(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper().replace("-", "")
    return cleaned or None


def parse_track(payload: Any) -> SpotifyTrack | None:
    """Map one API track object to a :class:`SpotifyTrack`; None if unusable.

    Local files, podcast episodes and tracks Spotify has withdrawn (no id) have
    nothing a Soulseek search could find reliably, so they are skipped.
    """
    if not isinstance(payload, dict) or payload.get("is_local"):
        return None
    if payload.get("type", "track") != "track":
        return None
    spotify_id = payload.get("id")
    name = payload.get("name")
    artists = tuple(
        a["name"] for a in payload.get("artists") or [] if isinstance(a, dict) and a.get("name")
    )
    if not spotify_id or not name or not artists:
        return None
    album = payload.get("album") or {}
    duration = payload.get("duration_ms")
    return SpotifyTrack(
        spotify_id=spotify_id,
        artists=artists,
        title=name,
        album=album.get("name") or None,
        duration_ms=duration if isinstance(duration, int) and duration > 0 else None,
        isrc=_normalize_isrc((payload.get("external_ids") or {}).get("isrc")),
    )


def _user_access_token(secrets: Secrets) -> str:  # pragma: no cover - live network
    """Mint a user access token from SPOTIFY_REFRESH_TOKEN.

    Spotify requires *user* authorization for playlist reads on dev-mode apps
    (since 2025), so the refresh token is the only reliable way to poll.
    """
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


class _Spotipy:  # pragma: no cover - live network; exercised through fakes
    """:class:`SpotifyAPI` over spotipy. Its retries honour 429 Retry-After."""

    def __init__(self, secrets: Secrets) -> None:
        import spotipy

        self._client = spotipy.Spotify(
            auth=_user_access_token(secrets), retries=5, backoff_factor=0.8
        )

    def playlist(self, ref: str) -> Playlist:
        parsed = _ref(ref)
        if parsed is None or parsed[0] != "playlist":
            raise SpotifyError(f"not a Spotify playlist: {ref!r}")
        try:
            meta = self._client.playlist(parsed[1], fields="name")
            tracks: list[SpotifyTrack] = []
            page = self._client.playlist_items(parsed[1], additional_types=("track",))
            while page is not None:
                for item in page.get("items", []):
                    # The 2026 API nests the track under "item"; older ones use "track".
                    track = parse_track(item.get("track") or item.get("item"))
                    if track is not None:
                        tracks.append(track)
                page = self._client.next(page) if page.get("next") else None
        except Exception as exc:
            raise SpotifyError(f"Spotify API error for {ref}: {exc}") from exc
        return Playlist(name=(meta or {}).get("name"), tracks=tracks)

    def track(self, ref: str) -> SpotifyTrack:
        parsed = _ref(ref)
        if parsed is None or parsed[0] != "track":
            raise SpotifyError(f"not a Spotify track: {ref!r}")
        try:
            track = parse_track(self._client.track(parsed[1]))
        except Exception as exc:
            raise SpotifyError(f"Spotify API error for {ref}: {exc}") from exc
        if track is None:
            raise SpotifyError(f"Spotify returned no usable track for {ref}")
        return track

    def search(self, query: str) -> SpotifyTrack | None:
        try:
            result = self._client.search(q=query, type="track", limit=1)
        except Exception as exc:
            raise SpotifyError(f"Spotify search failed for {query!r}: {exc}") from exc
        items = ((result or {}).get("tracks") or {}).get("items") or []
        return parse_track(items[0]) if items else None


def connect(secrets: Secrets) -> SpotifyAPI:
    """A live Spotify client, or :class:`SpotifyError` naming what's missing."""
    if not (secrets.spotify_client_id and secrets.spotify_client_secret):
        raise SpotifyError(
            "Spotify credentials missing. Set SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET in .env."
        )
    if not secrets.spotify_refresh_token:
        raise SpotifyError(
            f"Spotify needs a one-time login for playlist reads. Run '{_AUTH_COMMAND}'."
        )
    return _Spotipy(secrets)
