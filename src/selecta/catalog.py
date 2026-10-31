# SPDX-License-Identifier: AGPL-3.0-or-later
"""The catalog: turn Spotify listings into wanted tracks, deduplicated up front.

Deduplication happens here, before anything is searched for. Every Spotify
track a playlist lists is matched against the ledger — by Spotify id, then
ISRC, then normalized primary-artist + title — and only a recording selecta
has never seen becomes a new ``wanted`` row. The same song in five playlists
is one row with five memberships, and is downloaded once.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from selecta.config import WatchlistEntry
from selecta.db import Database, Identity, Track
from selecta.spotify import SpotifyAPI, SpotifyError, SpotifyTrack, is_track_ref

_log = logging.getLogger(__name__)

__all__ = [
    "EnqueueResult",
    "Matcher",
    "PollSummary",
    "enqueue",
    "normalize_track_key",
    "poll_playlists",
]

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _norm_text(value: str | None) -> str:
    return _NON_ALNUM.sub(" ", (value or "").lower()).strip()


def normalize_track_key(artist: str | None, title: str | None) -> str:
    """A dedup key from artist+title: case/punctuation-insensitive, word-preserving.

    Remix/edit suffixes are *kept* (they live in the title's words), so
    "Glue" and "Glue (Bicep Remix)" yield distinct keys and never merge.
    """
    return f"{_norm_text(artist)}|{_norm_text(title)}"


class Matcher:
    """Identity lookup over the ledger: Spotify id, then ISRC, then artist+title.

    Built once per poll and updated as rows are added, so a playlist of N
    tracks costs N dictionary lookups rather than N table scans.
    """

    def __init__(self, db: Database) -> None:
        self._by_id: dict[str, int] = {}
        self._by_isrc: dict[str, int] = {}
        self._by_key: dict[str, int] = {}
        for identity in db.identities():
            self._remember(identity)

    def _remember(self, identity: Identity) -> None:
        self._by_id.setdefault(identity.spotify_id, identity.id)
        if identity.isrc:
            self._by_isrc.setdefault(identity.isrc, identity.id)
        self._by_key.setdefault(normalize_track_key(identity.artist, identity.title), identity.id)

    def find(self, track: SpotifyTrack) -> int | None:
        """The ledger row for this recording, if selecta already has one."""
        if track.spotify_id in self._by_id:
            return self._by_id[track.spotify_id]
        if track.isrc and track.isrc in self._by_isrc:
            return self._by_isrc[track.isrc]
        return self._by_key.get(normalize_track_key(track.artist, track.title))

    def add(self, track_id: int, track: SpotifyTrack) -> None:
        self._remember(
            Identity(track_id, track.spotify_id, track.isrc, track.artist, track.title)
        )


def _match_or_add(db: Database, matcher: Matcher, track: SpotifyTrack) -> tuple[int, bool]:
    """``(track_id, is_new)`` for one Spotify track."""
    existing = matcher.find(track)
    if existing is not None:
        # Matched on artist+title: teach the row the stronger key for next time.
        db.fill_isrc(existing, track.isrc)
        return existing, False
    track_id = db.add_wanted(track)
    matcher.add(track_id, track)
    return track_id, True


@dataclass
class PollSummary:
    playlists: int = 0
    new: int = 0  # recordings selecta had never seen: now wanted
    matched: int = 0  # already in the ledger (downloaded, or wanted via another list)
    removed: int = 0  # memberships Spotify no longer lists
    skipped: int = 0  # playlists that could not be read this run


def poll_playlists(
    db: Database, entries: list[WatchlistEntry], api: SpotifyAPI
) -> PollSummary:
    """Read every watched playlist and reconcile the ledger with it.

    A playlist that fails to read is skipped for this run with its
    memberships untouched — an expired token or an outage must never look
    like every track being removed.
    """
    summary = PollSummary()
    matcher = Matcher(db)
    for entry in entries:
        try:
            playlist = api.playlist(entry.source)
        except SpotifyError as exc:
            _log.warning("skipping %s: %s", entry.source, exc)
            summary.skipped += 1
            continue
        summary.playlists += 1
        _log.info("polled %s: %d track(s)", playlist.name or entry.source, len(playlist.tracks))
        playlist_id = db.upsert_playlist(entry.source, entry.name or playlist.name)
        listed: set[int] = set()
        with db.batch():
            for track in playlist.tracks:
                track_id, is_new = _match_or_add(db, matcher, track)
                if is_new:
                    summary.new += 1
                elif track_id not in listed:
                    summary.matched += 1
                listed.add(track_id)
                db.add_membership(playlist_id, track_id)
            for member in db.tracks_in_playlist(playlist_id, active_only=True):
                if member.id not in listed:
                    _log.info("%s left %s", member.label, playlist.name or entry.source)
                    db.mark_membership_removed(playlist_id, member.id)
                    summary.removed += 1
            db.mark_playlist_synced(playlist_id)
    dropped = db.drop_unwanted()
    if dropped:
        _log.info("dropped %d wanted track(s) no playlist lists any more", dropped)
    return summary


@dataclass(frozen=True)
class EnqueueResult:
    outcome: str  # "queued" | "duplicate"
    track: Track


def enqueue(db: Database, request: str, api: SpotifyAPI) -> EnqueueResult:
    """Want one track: a Spotify track link, or a query resolved by Spotify search.

    Either way the track enters the ledger with full Spotify metadata, so a
    one-off is matched, downloaded and deduplicated exactly like a playlist
    track. Manual tracks are never pruned.
    """
    if is_track_ref(request):
        track = api.track(request)
    else:
        found = api.search(request)
        if found is None:
            raise SpotifyError(f"Spotify has no track matching {request!r}.")
        track = found
    matcher = Matcher(db)
    existing = matcher.find(track)
    if existing is not None:
        db.set_manual(existing)
        row = db.get_track(existing)
        assert row is not None
        return EnqueueResult("duplicate", row)
    track_id = db.add_wanted(track, manual=True)
    row = db.get_track(track_id)
    assert row is not None
    return EnqueueResult("queued", row)
