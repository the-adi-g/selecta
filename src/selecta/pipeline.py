# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pipeline steps, free of any presentation concern.

Each step takes a :class:`Database` and a :class:`PipelineContext` and returns a
result object describing what happened — including *why* it did nothing, so the
caller can explain a no-op without re-deriving the reason. The CLI and the web
UI both render these.

``sync`` is reconcile → poll → download → ingest; ``run`` is sync → dedup.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from selecta.catalog import PollSummary
from selecta.config import AppPaths, Secrets, Settings, Watchlist
from selecta.db import Database, TrackStatus
from selecta.library import DedupResult, IngestSummary, ReconcileResult
from selecta.spotify import SpotifyAPI
from selecta.sync import DownloadSummary, default_runner

_log = logging.getLogger(__name__)

__all__ = [
    "PipelineContext",
    "SkipReason",
    "SyncStep",
    "dedup_step",
    "ensure_downloader",
    "ingest_step",
    "sync_step",
]


class SkipReason(StrEnum):
    """Why a step did nothing. Rendered as advice, so each is actionable."""

    EMPTY_WATCHLIST = "empty_watchlist"
    NO_SPOTIFY = "no_spotify"
    NO_SOULSEEK_CREDENTIALS = "no_soulseek_credentials"


def _default_spotify(secrets: Secrets) -> SpotifyAPI:
    from selecta.spotify import connect

    return connect(secrets)


@dataclass(frozen=True)
class PipelineContext:
    """Everything a run needs, loaded once by the caller."""

    paths: AppPaths
    settings: Settings
    secrets: Secrets
    watchlist: Watchlist
    spotify: Callable[[Secrets], SpotifyAPI] = _default_spotify
    runner: Callable[..., int] = default_runner  # runs sockseek; tests substitute a fake


@dataclass
class SyncStep:
    reconcile: ReconcileResult
    poll: PollSummary | None = None
    poll_skipped: SkipReason | None = None
    poll_error: str | None = None
    download: DownloadSummary | None = None
    download_skipped: SkipReason | None = None
    ingest: IngestSummary | None = None


def ensure_downloader(paths: AppPaths, settings: Settings) -> Path:
    """Path to the pinned sockseek binary, fetching it if this host lacks it."""
    from selecta.sync import SLDL_RELEASE, ensure_sldl

    return ensure_sldl(paths.bin_dir, release=settings.sync.sldl_release or SLDL_RELEASE)


def sync_step(db: Database, ctx: PipelineContext) -> SyncStep:
    """Bring the library up to date with every watched playlist.

    1. reconcile — a downloaded file that went missing is wanted again;
    2. poll — read each playlist from Spotify, want what the ledger lacks;
    3. download — one sockseek run for every wanted track;
    4. ingest — tag each new file with its Spotify metadata and place it.

    A poll that cannot reach Spotify still lets already-wanted tracks download.
    """
    from selecta.catalog import poll_playlists
    from selecta.library import ingest_tracks, reconcile, staging_dir
    from selecta.spotify import SpotifyError
    from selecta.sync import download_wanted

    result = SyncStep(reconcile=reconcile(db))

    if not ctx.watchlist.entries:
        result.poll_skipped = SkipReason.EMPTY_WATCHLIST
    else:
        try:
            api = ctx.spotify(ctx.secrets)
        except SpotifyError as exc:
            result.poll_skipped = SkipReason.NO_SPOTIFY
            result.poll_error = str(exc)
        else:
            result.poll = poll_playlists(db, ctx.watchlist.entries, api)

    wanted = db.tracks_by_status(TrackStatus.WANTED)
    if wanted and not (ctx.secrets.slsk_user and ctx.secrets.slsk_pass):
        result.download_skipped = SkipReason.NO_SOULSEEK_CREDENTIALS
    elif wanted:
        run_id = db.start_sync_run()
        result.download = download_wanted(
            db,
            wanted,
            settings=ctx.settings,
            secrets=ctx.secrets,
            binary=ensure_downloader(ctx.paths, ctx.settings),
            staging_dir=staging_dir(ctx.settings),
            work_dir=ctx.paths.data_dir,
            runner=ctx.runner,
        )
        db.finish_sync_run(
            run_id, added=result.download.downloaded, failed=result.download.missed
        )

    result.ingest = ingest_tracks(db, ctx.settings)
    return result


def ingest_step(db: Database, ctx: PipelineContext) -> IngestSummary:
    """Tag and place already-downloaded files, without polling or downloading."""
    from selecta.library import ingest_tracks

    return ingest_tracks(db, ctx.settings)


def dedup_step(db: Database) -> DedupResult:
    """Collapse duplicate recordings among the files selecta owns."""
    from selecta.library import dedup

    return dedup(db)
