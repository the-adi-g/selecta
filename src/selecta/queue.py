# SPDX-License-Identifier: AGPL-3.0-or-later
"""The request queue: enqueue, playlist polling, drain."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from selecta.config import Secrets, Settings, WatchlistEntry
from selecta.db import Database, QueueStatus, SourceChannel
from selecta.library import normalize_track_key
from selecta.spotify import (
    PlaylistReader,
    SpotifyError,
    SpotifyTrack,
    is_spotify_ref,
    read_playlist_tracks,
)
from selecta.sync import default_runner, download_source

if TYPE_CHECKING:
    from selecta.feeds import Feed

_log = logging.getLogger(__name__)

__all__ = [
    "DrainSummary",
    "EnqueueResult",
    "PollSummary",
    "drain_queue",
    "enqueue",
    "parse_artist_title",
    "poll_playlists",
]


def parse_artist_title(raw: str) -> tuple[str | None, str | None]:
    """Split an ``artist - title`` string; otherwise treat the whole as a title."""
    text = raw.strip()
    for sep in (" - ", " – ", " — "):  # hyphen + en/em dashes
        if sep in text:
            artist, _, title = text.partition(sep)
            return artist.strip() or None, title.strip() or None
    return None, text or None


@dataclass(frozen=True)
class EnqueueResult:
    outcome: str  # "queued" | "duplicate"
    queue_id: int | None = None
    track_id: int | None = None  # set when deduped against an existing track


def enqueue(
    db: Database,
    raw_input: str,
    *,
    channel: SourceChannel | str = SourceChannel.CLI,
    playlist_id: int | None = None,
    resolved_artist: str | None = None,
    resolved_title: str | None = None,
    spotify_uri: str | None = None,
    isrc: str | None = None,
) -> EnqueueResult:
    """Add a request to the queue unless it's already a track or in flight.

    Pre-search dedup: identity is the ISRC when available (the strongest key
    for a recording), falling back to the normalized artist+title. A match
    skips the search — and if it matched an existing track and ``playlist_id``
    is given, membership is recorded (plus the ISRC backfilled).
    """
    if spotify_uri is None and is_spotify_ref(raw_input):
        spotify_uri = raw_input
    if resolved_artist is None and resolved_title is None:
        resolved_artist, resolved_title = parse_artist_title(raw_input)

    key = (
        normalize_track_key(resolved_artist, resolved_title)
        if (resolved_artist or resolved_title)
        else None
    )

    if isrc is not None or key is not None:
        for track in db.all_tracks():
            matched = (isrc is not None and track.isrc == isrc) or (
                key is not None and normalize_track_key(track.artist, track.title) == key
            )
            if matched:
                if playlist_id is not None:
                    db.add_membership(playlist_id, track.id)
                if isrc is not None and track.isrc is None:
                    db.fill_track_meta(track.id, isrc=isrc)
                return EnqueueResult("duplicate", track_id=track.id)
        for item in db.active_queue_items():
            if (isrc is not None and item.isrc == isrc) or (
                key is not None
                and normalize_track_key(item.resolved_artist, item.resolved_title) == key
            ):
                return EnqueueResult("duplicate", queue_id=item.id)

    queue_id = db.enqueue_raw(
        source_channel=channel,
        raw_input=raw_input,
        resolved_artist=resolved_artist,
        resolved_title=resolved_title,
        spotify_uri=spotify_uri,
        playlist_id=playlist_id,
        isrc=isrc,
    )
    return EnqueueResult("queued", queue_id=queue_id)


@dataclass
class PollSummary:
    playlists: int = 0
    queued: int = 0
    duplicates: int = 0
    skipped: int = 0


def poll_playlists(
    db: Database,
    entries: list[WatchlistEntry],
    secrets: Secrets,
    *,
    reader: PlaylistReader = read_playlist_tracks,
    resolver: Callable[[str], Feed | None] | None = None,
) -> PollSummary:
    """Poll every watched feed (Spotify playlist, local list) and enqueue the diff.

    Loose-query entries are left for ``sync``. A feed that fails to read is
    skipped for this run — its memberships are left untouched, so a missing
    file or expired token can never sweep a playlist clean. Each track that
    isn't already present is enqueued, with playlist membership recorded for
    duplicates so membership stays reconstructable.
    """
    from selecta.feeds import FeedError, resolve_feed

    if resolver is None:
        resolver = partial(resolve_feed, playlist_reader=reader)
    summary = PollSummary()
    for entry in entries:
        feed = resolver(entry.source)
        if feed is None:
            continue
        try:
            tracks: list[SpotifyTrack] = feed.read(secrets)
        except (FeedError, SpotifyError) as exc:
            _log.warning("skipping feed %s: %s", entry.source, exc)
            summary.skipped += 1
            continue
        summary.playlists += 1
        _log.info("polled %s: %d track(s) listed", feed.source, len(tracks))
        playlist_id = db.upsert_playlist(feed.source, entry.name or feed.default_name)
        matched_ids: set[int] = set()
        for st in tracks:
            result = enqueue(
                db,
                raw_input=f"{st.artist} - {st.title}" if st.artist else st.title,
                channel=feed.channel,
                playlist_id=playlist_id,
                resolved_artist=st.artist or None,
                resolved_title=st.title,
                spotify_uri=st.uri,
                isrc=st.isrc,
            )
            if result.outcome == "queued":
                summary.queued += 1
            else:
                summary.duplicates += 1
                if result.track_id is not None:
                    matched_ids.add(result.track_id)
        # Members no longer in the listing: keep the file, flag the membership
        # so `status` can report "removed from playlist, still local".
        for member in db.tracks_in_playlist(playlist_id):
            if member.id not in matched_ids:
                _log.info(
                    "poll: %s - %s no longer in %s; marking membership removed",
                    member.artist, member.title, feed.source,
                )
                db.mark_membership_removed(playlist_id, member.id)
        db.mark_playlist_synced(playlist_id)
    return summary


@dataclass
class DrainSummary:
    done: int = 0
    failed: int = 0
    track_ids: list[int] = field(default_factory=list)


def drain_queue(
    db: Database,
    settings: Settings,
    secrets: Secrets,
    *,
    binary: Path,
    output_dir: Path,
    work_dir: Path,
    runner: Callable[..., int] = default_runner,
) -> DrainSummary:
    """Process pending queue items: search via sldl, ingest, update status.

    Idempotent: only ``pending`` items are drained, and each is marked
    ``downloading`` → ``done``/``failed`` as it goes.
    """
    summary = DrainSummary()
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    pending = db.queue_by_status(QueueStatus.PENDING)
    if pending:
        _log.info("draining queue: %d pending item(s)", len(pending))
    for item in pending:
        db.set_queue_status(item.id, QueueStatus.DOWNLOADING)
        source = item.spotify_uri or item.raw_input
        try:
            outcome = download_source(
                db,
                entry=WatchlistEntry(source=source),
                settings=settings,
                secrets=secrets,
                binary=binary,
                output_dir=output_dir,
                index_path=work_dir / f"_queue_{item.id}.csv",
                runner=runner,
                playlist_id=item.playlist_id,
            )
        except Exception as exc:  # noqa: BLE001 - one bad item must not abort the drain
            db.set_queue_status(item.id, QueueStatus.FAILED, note=str(exc))
            summary.failed += 1
            continue
        if outcome.added > 0:
            db.set_queue_status(item.id, QueueStatus.DONE)
            summary.done += 1
            summary.track_ids.extend(outcome.track_ids)
            if item.isrc is not None:
                for track_id in outcome.track_ids:
                    db.fill_track_meta(track_id, isrc=item.isrc)
        else:
            note = f"sldl exit {outcome.process_rc}" if outcome.process_rc else "not found"
            db.set_queue_status(item.id, QueueStatus.FAILED, note=note)
            summary.failed += 1
    return summary
