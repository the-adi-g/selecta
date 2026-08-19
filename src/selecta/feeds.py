# SPDX-License-Identifier: AGPL-3.0-or-later
"""Watchlist feeds: anything pollable that yields tracks (Spotify, local lists)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path

from selecta.config import Secrets
from selecta.db import SourceChannel
from selecta.naming import parse_artist_title
from selecta.spotify import (
    LIKED_SOURCE,
    TOP_SOURCE,
    PlaylistReader,
    SpotifyTrack,
    is_spotify_url,
    read_liked_tracks,
    read_playlist_tracks,
    read_top_tracks,
)

__all__ = [
    "Feed",
    "FeedError",
    "FeedKind",
    "canonical_source",
    "is_downloadable_source",
    "is_feed_source",
    "read_txt_feed",
    "resolve_feed",
]


class FeedError(RuntimeError):
    """A feed source exists in the watchlist but cannot be read right now."""


class FeedKind(StrEnum):
    SPOTIFY_PLAYLIST = "spotify_playlist"
    SPOTIFY_LIKED = "spotify_liked"
    SPOTIFY_TOP = "spotify_top"
    LOCAL_TXT = "local_txt"


@dataclass(frozen=True)
class Feed:
    """A resolved watchlist source: where its tracks come from this poll."""

    source: str
    kind: FeedKind
    default_name: str | None
    channel: SourceChannel
    read: Callable[[Secrets], list[SpotifyTrack]]


def _is_txt_source(source: str) -> bool:
    return source.lower().endswith(".txt")


def canonical_source(source: str) -> str:
    """The stable key stored in the watchlist and ``playlists.source``.

    Local list paths are made absolute so polling from any cwd hits the same
    playlist row; other sources pass through untouched.
    """
    if _is_txt_source(source):
        return str(Path(source).expanduser().resolve())
    return source


def is_feed_source(source: str) -> bool:
    """Can this string be watched (vs a loose query for ``enqueue``)?"""
    return resolve_feed(source) is not None


def is_downloadable_source(source: str) -> bool:
    """Should ``sync`` hand this source to sockseek directly?

    Spotify playlist URLs and loose queries are sockseek inputs; poll-only
    feeds (local lists) must never reach it — their *lines* are enqueued
    individually by the poll instead.
    """
    feed = resolve_feed(source)
    return feed is None or feed.kind is FeedKind.SPOTIFY_PLAYLIST


def read_txt_feed(path: Path) -> list[SpotifyTrack]:
    """Parse a local list: one ``Artist - Title`` per line, ``#`` comments.

    A missing/unreadable file raises :class:`FeedError` — never an empty
    list, because "no tracks" would sweep every membership as removed.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FeedError(f"can't read local list {path}: {exc}") from exc
    tracks: list[SpotifyTrack] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        artist, title = parse_artist_title(stripped)
        tracks.append(SpotifyTrack(artist=artist or "", title=title or stripped))
    return tracks


def resolve_feed(
    source: str, *, playlist_reader: PlaylistReader = read_playlist_tracks
) -> Feed | None:
    """Map a watchlist source string onto a :class:`Feed`, or ``None``.

    ``None`` means "not pollable" — a loose query that only ``sync``/sockseek
    can handle.
    """
    normalized = source.strip().lower()
    if normalized == LIKED_SOURCE:
        return Feed(
            source=LIKED_SOURCE,
            kind=FeedKind.SPOTIFY_LIKED,
            default_name="Liked Songs",
            channel=SourceChannel.SPOTIFY_POLL,
            read=partial(read_liked_tracks, LIKED_SOURCE),
        )
    if normalized == TOP_SOURCE:
        return Feed(
            source=TOP_SOURCE,
            kind=FeedKind.SPOTIFY_TOP,
            default_name="Top Tracks",
            channel=SourceChannel.SPOTIFY_POLL,
            read=partial(read_top_tracks, TOP_SOURCE),
        )
    if is_spotify_url(source):
        return Feed(
            source=source,
            kind=FeedKind.SPOTIFY_PLAYLIST,
            default_name=None,
            channel=SourceChannel.SPOTIFY_POLL,
            read=partial(playlist_reader, source),
        )
    if _is_txt_source(source):
        path = Path(canonical_source(source))
        return Feed(
            source=str(path),
            kind=FeedKind.LOCAL_TXT,
            default_name=path.stem,
            channel=SourceChannel.TXT_POLL,
            read=lambda _secrets: read_txt_feed(path),
        )
    return None
