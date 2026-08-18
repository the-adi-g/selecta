# SPDX-License-Identifier: AGPL-3.0-or-later
"""The request queue: enqueue, multi-playlist polling, drain.

Watched Spotify playlists and one-off ``enqueue`` requests feed one shared
:data:`queue`, with **pre-search deduplication** as the third dedup
point (after content-hash and prefer-lossless): before spending a Soulseek
search, a candidate is matched against existing tracks *and* active queue rows.

This module is deterministic and offline-testable: Spotify reading and the sldl
runner are both injected.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from selecta.config import Secrets, Settings, WatchlistEntry
from selecta.db import Database, QueueStatus, SourceChannel
from selecta.library import normalize_track_key
from selecta.spotify import (
    PlaylistReader,
    SpotifyTrack,
    is_spotify_ref,
    is_spotify_url,
    read_playlist_tracks,
)
from selecta.sync import default_runner, download_source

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
) -> EnqueueResult:
    """Add a request to the queue unless it's already a track or in flight.

    Pre-search dedup (§15.2): if the normalized artist+title already exists as a
    track or an active queue row, no search is queued — and if it matched an
    existing track and ``playlist_id`` is given, membership is recorded.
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

    if key is not None:
        for track in db.all_tracks():
            if normalize_track_key(track.artist, track.title) == key:
                if playlist_id is not None:
                    db.add_membership(playlist_id, track.id)
                return EnqueueResult("duplicate", track_id=track.id)
        for item in db.active_queue_items():
            if normalize_track_key(item.resolved_artist, item.resolved_title) == key:
                return EnqueueResult("duplicate", queue_id=item.id)

    queue_id = db.enqueue_raw(
        source_channel=channel,
        raw_input=raw_input,
        resolved_artist=resolved_artist,
        resolved_title=resolved_title,
        spotify_uri=spotify_uri,
        playlist_id=playlist_id,
    )
    return EnqueueResult("queued", queue_id=queue_id)


@dataclass
class PollSummary:
    playlists: int = 0
    queued: int = 0
    duplicates: int = 0


def poll_playlists(
    db: Database,
    entries: list[WatchlistEntry],
    secrets: Secrets,
    *,
    reader: PlaylistReader = read_playlist_tracks,
) -> PollSummary:
    """Poll every watched Spotify playlist and enqueue the diff (§15.1A).

    Non-Spotify watchlist entries are left for ``sync``; each Spotify track that
    isn't already present is enqueued, with playlist membership recorded for
    duplicates so playlist membership stays reconstructable.
    """
    summary = PollSummary()
    for entry in entries:
        if not is_spotify_url(entry.source):
            continue
        summary.playlists += 1
        playlist_id = db.upsert_playlist(entry.source, entry.name)
        tracks: list[SpotifyTrack] = reader(entry.source, secrets)
        for st in tracks:
            result = enqueue(
                db,
                raw_input=f"{st.artist} - {st.title}",
                channel=SourceChannel.SPOTIFY_POLL,
                playlist_id=playlist_id,
                resolved_artist=st.artist,
                resolved_title=st.title,
                spotify_uri=st.uri,
            )
            if result.outcome == "queued":
                summary.queued += 1
            else:
                summary.duplicates += 1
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

    for item in db.queue_by_status(QueueStatus.PENDING):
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
        else:
            note = f"sldl exit {outcome.process_rc}" if outcome.process_rc else "not found"
            db.set_queue_status(item.id, QueueStatus.FAILED, note=note)
            summary.failed += 1
    return summary
