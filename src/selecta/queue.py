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
from selecta.db import Database, Identity, QueueStatus, SourceChannel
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
    "DedupIndex",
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


class DedupIndex:
    """Pre-search identity lookup over the library and the in-flight queue.

    Identity is the ISRC when we have one (the strongest key for a recording),
    falling back to the normalized artist+title. Built once and updated as rows
    are inserted, because the alternative — re-reading every track and
    re-normalizing its artist/title for *each* candidate — made a poll cost
    O(playlist x library): a 344-track playlist against a 300-track library ran
    ~100k key normalizations and 344 full table scans.
    """

    def __init__(self, db: Database) -> None:
        self._track_by_isrc: dict[str, int] = {}
        self._track_by_key: dict[str, int] = {}
        self._queued_by_isrc: dict[str, int] = {}
        self._queued_by_key: dict[str, int] = {}
        for identity in db.track_identities():
            self._remember(self._track_by_isrc, self._track_by_key, identity)
        for identity in db.active_queue_identities():
            self._remember(self._queued_by_isrc, self._queued_by_key, identity)

    @staticmethod
    def _remember(
        by_isrc: dict[str, int], by_key: dict[str, int], identity: Identity
    ) -> None:
        # First writer wins, matching the old linear scan's "first match" answer.
        if identity.isrc:
            by_isrc.setdefault(identity.isrc, identity.id)
        if identity.artist or identity.title:
            by_key.setdefault(
                normalize_track_key(identity.artist, identity.title), identity.id
            )

    def find_track(self, isrc: str | None, key: str | None) -> int | None:
        """The id of an existing track for this recording, if we have one."""
        return self._lookup(self._track_by_isrc, self._track_by_key, isrc, key)

    def knows_isrc(self, isrc: str) -> bool:
        """Whether some track already carries this ISRC (so no backfill is due)."""
        return isrc in self._track_by_isrc

    def find_queued(self, isrc: str | None, key: str | None) -> int | None:
        """The id of an in-flight queue row for this recording, if there is one."""
        return self._lookup(self._queued_by_isrc, self._queued_by_key, isrc, key)

    @staticmethod
    def _lookup(
        by_isrc: dict[str, int], by_key: dict[str, int], isrc: str | None, key: str | None
    ) -> int | None:
        if isrc is not None and isrc in by_isrc:
            return by_isrc[isrc]
        if key is not None and key in by_key:
            return by_key[key]
        return None

    def add_track(self, track_id: int, isrc: str | None, key: str | None) -> None:
        self._record(self._track_by_isrc, self._track_by_key, track_id, isrc, key)

    def add_queued(self, queue_id: int, isrc: str | None, key: str | None) -> None:
        self._record(self._queued_by_isrc, self._queued_by_key, queue_id, isrc, key)

    @staticmethod
    def _record(
        by_isrc: dict[str, int],
        by_key: dict[str, int],
        row_id: int,
        isrc: str | None,
        key: str | None,
    ) -> None:
        if isrc:
            by_isrc.setdefault(isrc, row_id)
        if key:
            by_key.setdefault(key, row_id)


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
    index: DedupIndex | None = None,
) -> EnqueueResult:
    """Add a request to the queue unless it's already a track or in flight.

    Pre-search dedup: identity is the ISRC when available (the strongest key
    for a recording), falling back to the normalized artist+title. A match
    skips the search — and if it matched an existing track and ``playlist_id``
    is given, membership is recorded (plus the ISRC backfilled).

    Callers enqueueing many requests (a playlist poll) should build one
    :class:`DedupIndex` and pass it in; it is kept up to date as rows are added.
    Omitting it builds a throwaway index, which is the right cost for the
    single-shot CLI path.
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
        if index is None:
            index = DedupIndex(db)
        track_id = index.find_track(isrc, key)
        if track_id is not None:
            if playlist_id is not None:
                db.add_membership(playlist_id, track_id)
            if isrc is not None and not index.knows_isrc(isrc):
                # Matched on artist+title, and no track carries this ISRC yet:
                # backfill it (COALESCE, so an existing value is safe) and teach
                # the index, so later candidates match on the stronger key.
                db.fill_track_meta(track_id, isrc=isrc)
                index.add_track(track_id, isrc, None)
            return EnqueueResult("duplicate", track_id=track_id)
        queued_id = index.find_queued(isrc, key)
        if queued_id is not None:
            return EnqueueResult("duplicate", queue_id=queued_id)

    queue_id = db.enqueue_raw(
        source_channel=channel,
        raw_input=raw_input,
        resolved_artist=resolved_artist,
        resolved_title=resolved_title,
        spotify_uri=spotify_uri,
        playlist_id=playlist_id,
        isrc=isrc,
    )
    if index is not None:
        index.add_queued(queue_id, isrc, key)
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
    # One index for the whole poll: every feed's tracks dedup against the same
    # snapshot, and newly-queued rows are folded in as we go.
    index = DedupIndex(db)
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
        # One transaction per feed: queue rows and membership flags are all
        # re-derived from the same listing if this batch is rolled back.
        with db.batch():
            for spotify_track in tracks:
                result = enqueue(
                    db,
                    raw_input=(
                        f"{spotify_track.artist} - {spotify_track.title}"
                        if spotify_track.artist
                        else spotify_track.title
                    ),
                    channel=feed.channel,
                    playlist_id=playlist_id,
                    resolved_artist=spotify_track.artist or None,
                    resolved_title=spotify_track.title,
                    spotify_uri=spotify_track.uri,
                    isrc=spotify_track.isrc,
                    index=index,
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
