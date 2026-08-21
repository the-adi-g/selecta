# SPDX-License-Identifier: AGPL-3.0-or-later
"""Watchlist operations, shared by every front-end.

These used to live inside the CLI command bodies. The web UI needs the same
behaviour, and a second implementation would drift — validation, source
normalisation, and the membership bookkeeping all have to agree, or the two
front-ends disagree about what is being watched.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from selecta.config import (
    WatchlistEntry,
    add_watchlist_entry,
    load_watchlist,
    remove_watchlist_entry,
)
from selecta.db import Database
from selecta.feeds import canonical_source, is_feed_source

__all__ = ["AddedSource", "SourceError", "UnwatchedSource", "add_source", "unwatch_source"]


class SourceError(ValueError):
    """A watchlist request that cannot be honoured, with a user-facing message."""


@dataclass(frozen=True)
class AddedSource:
    source: str
    total: int


@dataclass(frozen=True)
class UnwatchedSource:
    source: str
    display: str | None
    removed_from_watchlist: bool
    marked: int


def add_source(config_dir: Path, source: str, name: str | None = None) -> AddedSource:
    """Watch a Spotify playlist URL or a local .txt list."""
    if not is_feed_source(source):
        raise SourceError(
            f"{source!r} is not a watchable source. The watchlist holds Spotify "
            "playlist URLs and local .txt lists; use the queue for a single track."
        )
    resolved = canonical_source(source)
    if resolved.endswith(".txt") and not Path(resolved).is_file():
        raise SourceError(f"Local list not found: {resolved}")
    watchlist = add_watchlist_entry(config_dir, WatchlistEntry(source=resolved, name=name))
    return AddedSource(source=resolved, total=len(watchlist.entries))


def unwatch_source(db: Database, config_dir: Path, source: str) -> UnwatchedSource:
    """Stop watching a source and mark its tracks removed-from-playlist.

    Accepts the source URL/path or the friendly name. Files stay on disk —
    ``prune`` is the separate, explicit step that deletes them.
    """
    resolved = canonical_source(source)
    watchlist = load_watchlist(config_dir)
    entry = next(
        (
            e
            for e in watchlist.entries
            if e.source == resolved or (e.name or "").strip().lower() == source.strip().lower()
        ),
        None,
    )
    removed = False
    if entry is not None:
        _watchlist, removed = remove_watchlist_entry(config_dir, entry.source)

    found = db.find_playlist(entry.source if entry is not None else resolved)
    if found is None:
        if entry is None:
            raise SourceError(f"{source!r} matches nothing in the watchlist or the database.")
        return UnwatchedSource(
            source=entry.source, display=None, removed_from_watchlist=removed, marked=0
        )

    playlist_id, display = found
    marked = 0
    for track in db.tracks_in_playlist(playlist_id):
        db.mark_membership_removed(playlist_id, track.id)
        marked += 1
    return UnwatchedSource(
        source=entry.source if entry else resolved,
        display=display,
        removed_from_watchlist=removed,
        marked=marked,
    )
