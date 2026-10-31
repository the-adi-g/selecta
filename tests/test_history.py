"""History: --since parsing, event grouping, and the CLI report."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from conftest import track
from selecta.cli import app
from selecta.db import Database, EventKind
from selecta.history import describe_track, group_events, parse_since

runner = CliRunner()

_NOW = datetime(2026, 8, 19, 12, 0, 0, tzinfo=UTC)


def test_parse_since_relative_units() -> None:
    assert (_NOW - parse_since("7d", now=_NOW)).days == 7
    assert (_NOW - parse_since("24h", now=_NOW)).total_seconds() == 24 * 3600
    assert (_NOW - parse_since("2w", now=_NOW)).days == 14


def test_parse_since_iso_date() -> None:
    parsed = parse_since("2026-08-01")
    assert parsed.year == 2026 and parsed.month == 8 and parsed.day == 1
    assert parsed.tzinfo is not None


def test_parse_since_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="7d, 24h, 2w"):
        parse_since("next tuesday")


def test_group_events_buckets_by_kind() -> None:
    db = Database.open(":memory:")
    db.record_event(EventKind.TRACK_ADDED, title="A")
    db.record_event(EventKind.TRACK_FORGOTTEN, title="B")
    db.record_event(EventKind.TRACK_ADDED, title="C")
    db.conn.commit()
    grouped = group_events(db.events_since("1970"))
    assert [e.title for e in grouped["track_added"]] == ["A", "C"]
    assert [e.title for e in grouped["track_forgotten"]] == ["B"]
    assert "membership_added" not in grouped


def test_describe_track_fallbacks() -> None:
    db = Database.open(":memory:")
    db.record_event(EventKind.TRACK_ADDED, track_id=7, title="Glue", artist="Bicep")
    db.record_event(EventKind.TRACK_ADDED, track_id=8, title="Solo")
    db.record_event(EventKind.TRACK_ADDED, track_id=9)
    db.conn.commit()
    full, title_only, bare = db.events_since("1970")
    assert describe_track(full) == "Bicep - Glue"
    assert describe_track(title_only) == "Solo"
    assert describe_track(bare) == "track #9"


def _flags(tmp_path):
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    (config / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    return ["--config", str(config), "--data", str(data)]


def test_history_cli_reports_groups(tmp_path) -> None:
    flags = _flags(tmp_path)
    with Database.open(tmp_path / "data" / "pipeline.db") as db:
        tid = db.add_wanted(track("Glue", artists=("Bicep",)))
        db.record_download(tid, filepath="/a.flac", content_hash="h", format="flac")
        db.mark_ready(tid, filepath="/a.flac", content_hash="h")
        pid = db.upsert_playlist("spotify:playlist:w", "Wedding")
        db.add_membership(pid, tid)
        db.record_event(EventKind.TRACK_FORGOTTEN, title="Gone", artist="X", detail="/x.mp3")
        db.conn.commit()

    result = runner.invoke(app, [*flags, "history", "--since", "1d"])
    assert result.exit_code == 0, result.output
    assert "Added (1)" in result.output and "Bicep - Glue" in result.output
    assert "Playlist changes" in result.output and "Wedding" in result.output
    assert "Forgotten" in result.output and "X - Gone" in result.output


def test_history_cli_empty_state(tmp_path) -> None:
    result = runner.invoke(app, [*_flags(tmp_path), "history"])
    assert result.exit_code == 0
    assert "Nothing happened" in result.output


def test_history_cli_bad_since_exits_2(tmp_path) -> None:
    result = runner.invoke(app, [*_flags(tmp_path), "history", "--since", "yesterdayish"])
    assert result.exit_code == 2
    assert "7d, 24h, 2w" in result.output
