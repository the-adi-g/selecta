"""The pipeline steps, exercised without a CLI runner.

This is what pulling orchestration out of ``cli.py`` buys: each step's decisions
— including its reasons for doing nothing — are assertable directly, with no
Typer, no console, and no output parsing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from selecta.config import AppPaths, Secrets, Settings, Watchlist, WatchlistEntry
from selecta.db import Database, QueueStatus, SourceChannel, TrackStatus
from selecta.pipeline import (
    PipelineContext,
    SkipReason,
    analyze_step,
    dedup_step,
    inbox_step,
    poll_and_drain_step,
    sync_step,
    tag_step,
)


def _ctx(tmp_path: Path, **overrides: object) -> PipelineContext:
    defaults: dict[str, object] = {
        "paths": AppPaths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data"),
        "settings": Settings.model_validate({"library": {"path": str(tmp_path / "lib")}}),
        "secrets": Secrets(slsk_user="u", slsk_pass="p"),
        "watchlist": Watchlist(entries=[WatchlistEntry(source="spotify:playlist:x")]),
    }
    defaults.update(overrides)
    return PipelineContext(**defaults)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# sync_step: the two ways it declines to run
# --------------------------------------------------------------------------- #


def test_sync_step_skips_an_empty_watchlist(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    result = sync_step(db, _ctx(tmp_path, watchlist=Watchlist()))
    assert result.skipped is SkipReason.EMPTY_WATCHLIST
    assert result.sync is None and result.ingest is None


def test_sync_step_skips_without_soulseek_credentials(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    result = sync_step(db, _ctx(tmp_path, secrets=Secrets()))
    assert result.skipped is SkipReason.NO_CREDENTIALS


def test_sync_step_reports_no_skip_when_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import selecta.pipeline as pipeline
    from selecta.sync import SyncSummary

    monkeypatch.setattr(pipeline, "ensure_downloader", lambda _p, _s: tmp_path / "bin")
    monkeypatch.setattr(
        "selecta.sync.run_sync", lambda db, **kw: SyncSummary(run_id=1, added=2, failed=0)
    )
    db = Database.open(":memory:")
    result = sync_step(db, _ctx(tmp_path))
    assert result.skipped is None
    assert result.sync is not None and result.sync.added == 2
    assert result.ingest is not None


# --------------------------------------------------------------------------- #
# analyze_step
# --------------------------------------------------------------------------- #


def test_analyze_step_reports_nothing_to_do(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    assert analyze_step(db, _ctx(tmp_path)).skipped is SkipReason.NOTHING_TO_DO


def test_analyze_step_counts_waiting_tracks_when_essentia_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing Essentia is a skip with a count, never a crash — tracks wait."""
    import importlib.util

    db = Database.open(":memory:")
    db.upsert_track(content_hash="a", filepath=str(tmp_path / "a.flac"))
    db.upsert_track(content_hash="b", filepath=str(tmp_path / "b.flac"))
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: None if name == "essentia" else object()
    )

    result = analyze_step(db, _ctx(tmp_path))
    assert result.skipped is SkipReason.ESSENTIA_MISSING
    assert result.pending == 2
    assert result.summary is None
    # Nothing was demoted or lost; they are still waiting.
    assert len(db.tracks_by_status(TrackStatus.DOWNLOADED)) == 2


# --------------------------------------------------------------------------- #
# dedup_step / tag_step / inbox_step
# --------------------------------------------------------------------------- #


def test_dedup_step_reports_forgotten_and_kept(tmp_path: Path) -> None:
    present = tmp_path / "here.flac"
    present.write_bytes(b"x")
    db = Database.open(":memory:")
    kept = db.upsert_track(
        content_hash="a", filepath=str(present), artist="A", title="Song"
    )
    db.upsert_track(
        content_hash="b", filepath=str(tmp_path / "gone.flac"), artist="B", title="Other"
    )

    result = dedup_step(db)
    assert result.forgotten == [2], "the row whose file vanished is forgotten"
    assert kept in result.kept


def test_inbox_step_returns_none_without_a_configured_inbox(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    assert inbox_step(db, _ctx(tmp_path)) is None


def test_tag_step_passes_refresh_through(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    assert tag_step(db, _ctx(tmp_path), refresh=True).tagged == 0


# --------------------------------------------------------------------------- #
# poll_and_drain_step
# --------------------------------------------------------------------------- #


def test_poll_and_drain_skips_both_halves_when_there_is_nothing_to_do(
    tmp_path: Path,
) -> None:
    """A loose-query watchlist is not pollable, and an empty queue is not drained."""
    db = Database.open(":memory:")
    ctx = _ctx(tmp_path, watchlist=Watchlist(entries=[WatchlistEntry(source="Bicep - Glue")]))
    result = poll_and_drain_step(db, ctx)
    assert result.poll is None and result.drain is None


def test_poll_and_drain_drains_a_pending_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import selecta.pipeline as pipeline
    from selecta.queue import DrainSummary

    db = Database.open(":memory:")
    db.enqueue_raw(source_channel=SourceChannel.CLI, raw_input="Bicep - Glue")
    monkeypatch.setattr(pipeline, "ensure_downloader", lambda _p, _s: tmp_path / "bin")
    monkeypatch.setattr(
        "selecta.queue.drain_queue", lambda db, s, sec, **kw: DrainSummary(done=1)
    )

    ctx = _ctx(tmp_path, watchlist=Watchlist(entries=[WatchlistEntry(source="Bicep - Glue")]))
    result = poll_and_drain_step(db, ctx)
    assert result.drain is not None and result.drain.done == 1
    assert db.queue_by_status(QueueStatus.PENDING)  # the fake drain left it pending
