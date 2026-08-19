# SPDX-License-Identifier: AGPL-3.0-or-later
"""Manual imports: move user-owned audio files into the pipeline."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from selecta.config import Settings
from selecta.db import Database, SourceChannel, TrackStatus
from selecta.hashing import hash_file
from selecta.library import (
    IngestSummary,
    TrackMeta,
    Transcoder,
    ffmpeg_transcode_to_flac,
    ingest_tracks,
    read_metadata,
)
from selecta.sync import AUDIO_SUFFIXES

_log = logging.getLogger(__name__)

__all__ = ["ImportSummary", "collect_audio_files", "import_paths", "sweep_inbox"]

# Files still being written by a browser/finder copy.
PARTIAL_SUFFIXES = frozenset({".part", ".crdownload", ".tmp", ".download"})

# The playlists.source prefix for manual collections ("--playlist Wedding" ->
# source "manual:Wedding") — keeps them distinct from URLs and file paths.
MANUAL_SOURCE_PREFIX = "manual:"


@dataclass
class ImportSummary:
    imported: int = 0
    duplicates: int = 0
    failed: int = 0
    track_ids: list[int] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)

    def merge_ingest(self, ingest: IngestSummary) -> None:
        self.failed += ingest.failed
        self.failures.extend((str(tid), msg) for tid, msg in ingest.failures)


def collect_audio_files(paths: Iterable[Path]) -> list[Path]:
    """Expand files/directories into a sorted list of audio files.

    Dotfiles and partial-download suffixes are skipped so an in-progress
    browser download or macOS `._` sidecar never enters the pipeline.
    """
    out: set[Path] = set()
    for path in paths:
        candidates = sorted(path.rglob("*")) if path.is_dir() else [path]
        for file in candidates:
            if not file.is_file() or file.name.startswith("."):
                continue
            if file.suffix.lower() in PARTIAL_SUFFIXES:
                continue
            if file.suffix.lower() in AUDIO_SUFFIXES:
                out.add(file)
    return sorted(out)


def import_paths(
    db: Database,
    settings: Settings,
    paths: Iterable[Path],
    *,
    playlist_name: str | None = None,
    reader: Callable[[Path], TrackMeta] = read_metadata,
    transcoder: Transcoder = ffmpeg_transcode_to_flac,
) -> ImportSummary:
    """Move user-owned audio files into the library (registered + laid out).

    Idempotent: content already in the library is a duplicate — the source
    copy is removed (unless it *is* the canonical file) and, when a playlist
    is given, membership is still recorded. New content is registered with
    channel="import" and then run through the normal ingest (WAV→FLAC,
    rename into the library layout — which is what moves the file).
    """
    summary = ImportSummary()
    playlist_id: int | None = None
    if playlist_name:
        playlist_id = db.upsert_playlist(MANUAL_SOURCE_PREFIX + playlist_name, playlist_name)

    for file in collect_audio_files(paths):
        try:
            content_hash = hash_file(file)
        except OSError as exc:
            _log.error("import failed for %s: %s", file, exc)
            summary.failed += 1
            summary.failures.append((str(file), str(exc)))
            continue
        existing = db.get_track_by_hash(content_hash)
        if existing is not None:
            # Never upsert here: the conflict path would repoint the canonical
            # row's filepath at this stray copy.
            if playlist_id is not None:
                db.add_membership(playlist_id, existing.id)
            if file.resolve() != Path(existing.filepath).resolve():
                _log.info("import: %s duplicates track %d (%s); removing the copy",
                          file, existing.id, existing.filepath)
                file.unlink()
            summary.duplicates += 1
            continue
        meta = reader(file)
        track_id = db.upsert_track(
            content_hash=content_hash,
            filepath=str(file),
            title=meta.title,
            artist=meta.artist,
            album=meta.album,
            format=meta.format,
            isrc=meta.isrc,
            status=TrackStatus.DOWNLOADED,
            channel=SourceChannel.IMPORT,
        )
        if playlist_id is not None:
            db.add_membership(playlist_id, track_id)
        _log.info("imported %s as track %d (%s - %s)", file, track_id, meta.artist, meta.title)
        summary.imported += 1
        summary.track_ids.append(track_id)

    if summary.imported:
        summary.merge_ingest(ingest_tracks(db, settings, reader=reader, transcoder=transcoder))
    return summary


def sweep_inbox(
    db: Database,
    settings: Settings,
    *,
    min_age_seconds: float = 30.0,
    now: Callable[[], float] = time.time,
    reader: Callable[[Path], TrackMeta] = read_metadata,
    transcoder: Transcoder = ffmpeg_transcode_to_flac,
) -> ImportSummary | None:
    """Import everything sitting in the configured inbox folder.

    Returns ``None`` when no inbox is configured or the folder doesn't exist.
    Files modified within the last ``min_age_seconds`` are left for the next
    run — a half-copied file must never be hashed and moved.
    """
    inbox = settings.library.inbox_path
    if inbox is None or not inbox.is_dir():
        return None
    cutoff = now() - min_age_seconds
    all_files = collect_audio_files([inbox])
    settled = [file for file in all_files if file.stat().st_mtime <= cutoff]
    waiting = len(all_files) - len(settled)
    if waiting:
        _log.debug("inbox: %d file(s) modified <%ds ago, leaving for next run",
                   waiting, int(min_age_seconds))
    if settled:
        _log.info("inbox sweep: importing %d file(s) from %s", len(settled), inbox)
    return import_paths(db, settings, settled, reader=reader, transcoder=transcoder)
