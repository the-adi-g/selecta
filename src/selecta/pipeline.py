# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pipeline steps, free of any presentation concern.

Each step takes a :class:`Database` and a :class:`PipelineContext` and returns a
result object describing what happened — including *why* it did nothing, so the
caller can explain a no-op without re-deriving the reason. The CLI renders these;
the scheduler could just as well log them. Keeping the orchestration here is what
makes ``run`` testable without a Typer runner.
"""

from __future__ import annotations

import importlib.util
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from selecta.analyze import AnalyzeSummary
from selecta.config import AppPaths, Secrets, Settings, Watchlist
from selecta.db import Database
from selecta.importer import ImportSummary
from selecta.library import IngestSummary
from selecta.queue import DrainSummary, PollSummary
from selecta.sync import SyncSummary
from selecta.tag import TagSummary

_log = logging.getLogger(__name__)

__all__ = [
    "AnalyzeStep",
    "DedupStep",
    "PipelineContext",
    "PollDrainStep",
    "SkipReason",
    "SyncStep",
    "analyze_step",
    "dedup_step",
    "ensure_downloader",
    "inbox_step",
    "poll_and_drain_step",
    "scan_step",
    "sync_step",
    "tag_step",
]


class SkipReason(StrEnum):
    """Why a step did nothing. Rendered as advice, so each is actionable."""

    EMPTY_WATCHLIST = "empty_watchlist"
    NO_CREDENTIALS = "no_credentials"
    NOTHING_TO_DO = "nothing_to_do"
    ESSENTIA_MISSING = "essentia_missing"


@dataclass(frozen=True)
class PipelineContext:
    """Everything a run needs, loaded once by the caller."""

    paths: AppPaths
    settings: Settings
    secrets: Secrets
    watchlist: Watchlist


@dataclass
class SyncStep:
    skipped: SkipReason | None = None
    sync: SyncSummary | None = None
    ingest: IngestSummary | None = None


@dataclass
class PollDrainStep:
    poll: PollSummary | None = None
    drain: DrainSummary | None = None


@dataclass
class DedupStep:
    forgotten: list[int] = field(default_factory=list)
    kept: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)


@dataclass
class AnalyzeStep:
    skipped: SkipReason | None = None
    pending: int = 0
    summary: AnalyzeSummary | None = None


def ensure_downloader(paths: AppPaths, settings: Settings) -> Path:
    """Path to the pinned sockseek binary, fetching it if this host lacks it."""
    from selecta.sync import SLDL_RELEASE, ensure_sldl

    return ensure_sldl(paths.bin_dir, release=settings.sync.sldl_release or SLDL_RELEASE)


def sync_step(db: Database, ctx: PipelineContext) -> SyncStep:
    """Download each watched source via sockseek, then organize what landed."""
    from selecta.library import ingest_tracks
    from selecta.sync import run_sync

    if not ctx.watchlist.entries:
        return SyncStep(skipped=SkipReason.EMPTY_WATCHLIST)
    if not (ctx.secrets.slsk_user and ctx.secrets.slsk_pass):
        return SyncStep(skipped=SkipReason.NO_CREDENTIALS)

    summary = run_sync(
        db,
        settings=ctx.settings,
        entries=ctx.watchlist.entries,
        secrets=ctx.secrets,
        binary=ensure_downloader(ctx.paths, ctx.settings),
        # Download straight into the library: sockseek's skip-existing check
        # then sees what is already there instead of re-fetching it, and there
        # is exactly one place files ever live. Ingest renames in place.
        output_dir=ctx.settings.library.path,
        work_dir=ctx.paths.data_dir,
    )
    # Ingest organizes downloads into the library layout (WAV→FLAC, name_format).
    return SyncStep(sync=summary, ingest=ingest_tracks(db, ctx.settings))


def poll_and_drain_step(db: Database, ctx: PipelineContext) -> PollDrainStep:
    """Poll watched feeds into the queue, then drain whatever is pending."""
    from selecta.db import QueueStatus
    from selecta.feeds import resolve_feed
    from selecta.library import ingest_tracks
    from selecta.queue import drain_queue, poll_playlists

    result = PollDrainStep()
    if any(resolve_feed(entry.source) is not None for entry in ctx.watchlist.entries):
        result.poll = poll_playlists(db, ctx.watchlist.entries, ctx.secrets)

    if db.queue_by_status(QueueStatus.PENDING):
        result.drain = drain_queue(
            db,
            ctx.settings,
            ctx.secrets,
            binary=ensure_downloader(ctx.paths, ctx.settings),
            output_dir=ctx.settings.library.path,
            work_dir=ctx.paths.data_dir,
        )
        ingest_tracks(db, ctx.settings)
    return result


def inbox_step(db: Database, ctx: PipelineContext) -> ImportSummary | None:
    """Sweep the watched inbox folder, if one is configured. ``None`` if not."""
    from selecta.importer import sweep_inbox

    return sweep_inbox(db, ctx.settings)


def scan_step(db: Database, ctx: PipelineContext) -> ImportSummary | None:
    """Adopt untracked audio already in the library. ``None`` if it's missing."""
    from selecta.importer import scan_library

    return scan_library(db, ctx.settings)


def dedup_step(db: Database) -> DedupStep:
    """Reconcile the ledger against disk, then collapse duplicate recordings."""
    from selecta.library import dedup, reconcile

    gone = reconcile(db)
    result = dedup(db)
    return DedupStep(forgotten=gone.forgotten, kept=result.kept, removed=result.removed)


def analyze_step(db: Database, ctx: PipelineContext) -> AnalyzeStep:
    """Analyze everything new or stale. Degrades to a skip without Essentia."""
    from selecta.analyze import analyze_tracks, build_analyzer

    pending = db.tracks_needing_analysis(ctx.settings.analysis.analyzer_version)
    if not pending:
        return AnalyzeStep(skipped=SkipReason.NOTHING_TO_DO)
    if importlib.util.find_spec("essentia") is None:
        # Not fatal: the tracks stay queued and are analyzed once it's installed.
        return AnalyzeStep(skipped=SkipReason.ESSENTIA_MISSING, pending=len(pending))

    analyzer = build_analyzer(ctx.settings, models_dir=ctx.paths.models_dir)
    return AnalyzeStep(pending=len(pending), summary=analyze_tracks(db, analyzer))


def tag_step(db: Database, ctx: PipelineContext, *, refresh: bool = False) -> TagSummary:
    """Write analysis into the files' rekordbox-readable tag fields."""
    from selecta.tag import tag_tracks

    return tag_tracks(db, ctx.settings, refresh=refresh)
