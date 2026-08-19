"""Phase 12: queue, multi-playlist polling, and cross-channel pre-search dedup.

Spotify reads and the sldl runner are injected — no network, no real downloads.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from selecta.config import Secrets, Settings, WatchlistEntry
from selecta.db import Database, Identity, QueueStatus, SourceChannel, TrackStatus
from selecta.library import normalize_track_key
from selecta.queue import (
    DedupIndex,
    drain_queue,
    enqueue,
    parse_artist_title,
    poll_playlists,
)
from selecta.spotify import SpotifyTrack, is_spotify_url


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_validate({"library": {"path": str(tmp_path / "lib")}})


# --------------------------------------------------------------------------- #
# Parsing / detection
# --------------------------------------------------------------------------- #


def test_parse_artist_title_variants() -> None:
    assert parse_artist_title("Bicep - Glue") == ("Bicep", "Glue")
    assert parse_artist_title("Four Tet – Baby") == ("Four Tet", "Baby")  # en dash
    assert parse_artist_title("just a title") == (None, "just a title")


def test_is_spotify_url() -> None:
    assert is_spotify_url("https://open.spotify.com/playlist/abc")
    assert is_spotify_url("spotify:playlist:abc")
    assert not is_spotify_url("Bicep - Glue")


# --------------------------------------------------------------------------- #
# enqueue + pre-search dedup
# --------------------------------------------------------------------------- #


def test_enqueue_creates_pending() -> None:
    db = Database.open(":memory:")
    result = enqueue(db, "Bicep - Glue")
    assert result.outcome == "queued"
    items = db.queue_by_status(QueueStatus.PENDING)
    assert len(items) == 1
    assert items[0].resolved_artist == "Bicep" and items[0].source_channel == "cli"


def test_enqueue_dedups_against_existing_track() -> None:
    db = Database.open(":memory:")
    db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    result = enqueue(db, "bicep - glue")  # different case, same track
    assert result.outcome == "duplicate"
    assert result.track_id is not None
    assert db.queue_by_status(QueueStatus.PENDING) == []  # no search queued


def test_enqueue_dedup_adds_membership() -> None:
    db = Database.open(":memory:")
    tid = db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    pid = db.upsert_playlist("spotify://p", "Inbox")
    enqueue(db, "Bicep - Glue", playlist_id=pid)
    assert [t.id for t in db.tracks_in_playlist(pid)] == [tid]


def test_enqueue_dedups_by_isrc_despite_different_titles() -> None:
    db = Database.open(":memory:")
    tid = db.upsert_track(
        content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue", isrc="GBABC1234567"
    )
    pid = db.upsert_playlist("https://open.spotify.com/playlist/p", "P")
    result = enqueue(
        db, "Bicep - Glue (Original Mix)",
        playlist_id=pid, resolved_artist="Bicep", resolved_title="Glue (Original Mix)",
        isrc="GBABC1234567",
    )
    assert result.outcome == "duplicate" and result.track_id == tid
    assert [t.id for t in db.tracks_in_playlist(pid)] == [tid]


def test_enqueue_backfills_isrc_on_title_match() -> None:
    db = Database.open(":memory:")
    tid = db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    enqueue(db, "Bicep - Glue", isrc="GBABC1234567")
    track = db.get_track(tid)
    assert track is not None and track.isrc == "GBABC1234567"


def test_enqueue_stores_isrc_on_queue_row() -> None:
    db = Database.open(":memory:")
    result = enqueue(db, "Bicep - Glue", isrc="GBABC1234567")
    item = db.get_queue_item(result.queue_id or 0)
    assert item is not None and item.isrc == "GBABC1234567"


def test_isrc_columns_migrated() -> None:
    db = Database.open(":memory:")
    for table in ("tracks", "queue"):
        cols = {r["name"] for r in db.conn.execute(f"PRAGMA table_info({table})")}
        assert "isrc" in cols, table


def test_enqueue_dedups_against_active_queue() -> None:
    db = Database.open(":memory:")
    enqueue(db, "Bicep - Glue")
    result = enqueue(db, "Bicep - Glue")  # already queued
    assert result.outcome == "duplicate"
    assert len(db.queue_by_status(QueueStatus.PENDING)) == 1


# --------------------------------------------------------------------------- #
# poll_playlists
# --------------------------------------------------------------------------- #


def test_poll_enqueues_diff_and_dedups(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    # One track already in the library; the other is new.
    db.upsert_track(content_hash="h", filepath="/have.flac", artist="Bicep", title="Glue")

    def reader(url: str, secrets: Secrets) -> list[SpotifyTrack]:
        return [
            SpotifyTrack(artist="Bicep", title="Glue", uri="spotify:track:1"),  # dup
            SpotifyTrack(artist="Four Tet", title="Baby", uri="spotify:track:2"),  # new
        ]

    entries = [WatchlistEntry(source="https://open.spotify.com/playlist/x", name="Inbox")]
    summary = poll_playlists(db, entries, Secrets(), reader=reader)
    assert summary.playlists == 1
    assert summary.queued == 1 and summary.duplicates == 1
    pending = db.queue_by_status(QueueStatus.PENDING)
    assert len(pending) == 1 and pending[0].resolved_title == "Baby"
    assert pending[0].source_channel == SourceChannel.SPOTIFY_POLL.value


def test_poll_skips_non_spotify_entries() -> None:
    db = Database.open(":memory:")
    called = []

    def reader(url: str, secrets: Secrets) -> list[SpotifyTrack]:
        called.append(url)
        return []

    entries = [WatchlistEntry(source="Bicep - Glue")]  # loose query, not Spotify
    summary = poll_playlists(db, entries, Secrets(), reader=reader)
    assert summary.playlists == 0 and called == []


def test_poll_is_idempotent(tmp_path: Path) -> None:
    db = Database.open(":memory:")

    def reader(url: str, secrets: Secrets) -> list[SpotifyTrack]:
        return [SpotifyTrack(artist="Four Tet", title="Baby")]

    entries = [WatchlistEntry(source="spotify:playlist:x")]
    poll_playlists(db, entries, Secrets(), reader=reader)
    poll_playlists(db, entries, Secrets(), reader=reader)  # second poll: already queued
    assert len(db.queue_by_status(QueueStatus.PENDING)) == 1


# --------------------------------------------------------------------------- #
# drain_queue (sldl mocked)
# --------------------------------------------------------------------------- #


def _runner(track_name: str | None):
    """Fake sldl: drop a file + index when track_name given; otherwise 'not found'."""

    def runner(argv: list[str], *, cwd=None) -> int:
        output_dir = Path(argv[argv.index("--output-dir") + 1])
        index_path = Path(argv[argv.index("--index-path") + 1])
        output_dir.mkdir(parents=True, exist_ok=True)
        if track_name is None:
            index_path.write_text("filepath,artist,title,state\n", encoding="utf-8")
            return 0
        (output_dir / track_name).write_bytes(b"AUDIO")
        index_path.write_text(
            f"filepath,artist,title,state\n{track_name},Four Tet,Baby,Downloaded\n",
            encoding="utf-8",
        )
        return 0

    return runner


def test_drain_downloads_pending(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    qid = db.enqueue_raw(
        source_channel=SourceChannel.TELEGRAM, raw_input="Four Tet - Baby",
        resolved_artist="Four Tet", resolved_title="Baby",
    )
    summary = drain_queue(
        db, settings, Secrets(),
        binary=tmp_path / "sldl", output_dir=tmp_path / "out", work_dir=tmp_path / "work",
        runner=_runner("baby.flac"),
    )
    assert summary.done == 1 and summary.failed == 0
    assert db.get_queue_item(qid).status == QueueStatus.DONE.value  # type: ignore[union-attr]
    assert len(db.tracks_by_status(TrackStatus.DOWNLOADED)) == 1


def test_drain_marks_not_found_failed(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    qid = db.enqueue_raw(
        source_channel=SourceChannel.CLI, raw_input="Obscure - Track",
        resolved_artist="Obscure", resolved_title="Track",
    )
    summary = drain_queue(
        db, settings, Secrets(),
        binary=tmp_path / "sldl", output_dir=tmp_path / "out", work_dir=tmp_path / "work",
        runner=_runner(None),
    )
    assert summary.failed == 1
    item = db.get_queue_item(qid)
    assert item is not None and item.status == QueueStatus.FAILED.value
    assert item.note == "not found"


def test_drain_is_idempotent(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    db.enqueue_raw(source_channel=SourceChannel.CLI, raw_input="Four Tet - Baby",
                   resolved_artist="Four Tet", resolved_title="Baby")
    common = dict(
        binary=tmp_path / "sldl", output_dir=tmp_path / "out", work_dir=tmp_path / "work",
        runner=_runner("baby.flac"),
    )
    drain_queue(db, settings, Secrets(), **common)
    second = drain_queue(db, settings, Secrets(), **common)  # nothing pending now
    assert second.done == 0 and second.failed == 0


# --------------------------------------------------------------------------- #
# Migration upgrade path
# --------------------------------------------------------------------------- #


def test_poll_marks_membership_removed_and_readded(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    tid = db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    pid = db.upsert_playlist("https://open.spotify.com/playlist/p1", "Inbox")
    db.add_membership(pid, tid)
    entry = WatchlistEntry(source="https://open.spotify.com/playlist/p1", name="Inbox")

    # Playlist no longer lists the track -> membership flagged, file untouched.
    poll_playlists(db, [entry], Secrets(), reader=lambda _u, _s: [])
    stale = db.stale_memberships()
    assert [(name, t.id) for name, t in stale] == [("Inbox", tid)]

    # Track comes back -> flag clears.
    poll_playlists(
        db, [entry], Secrets(),
        reader=lambda _u, _s: [SpotifyTrack(artist="Bicep", title="Glue", uri=None)],
    )
    assert db.stale_memberships() == []


def test_membership_removed_column_migrated() -> None:
    db = Database.open(":memory:")
    cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(playlist_tracks)")}
    assert "removed_at" in cols


def test_drain_records_playlist_membership(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    pid = db.upsert_playlist("https://open.spotify.com/playlist/p1", "Inbox")
    enqueue(
        db, "Four Tet - Baby",
        channel=SourceChannel.SPOTIFY_POLL, playlist_id=pid,
        resolved_artist="Four Tet", resolved_title="Baby",
    )
    drain_queue(
        db, settings, Secrets(),
        binary=tmp_path / "sldl", output_dir=tmp_path / "out", work_dir=tmp_path / "work",
        runner=_runner("baby.flac"),
    )
    members = db.tracks_in_playlist(pid)
    assert [t.title for t in members] == ["Baby"]


def test_queue_playlist_id_column_migrated() -> None:
    db = Database.open(":memory:")
    cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(queue)")}
    assert "playlist_id" in cols


def test_queue_table_added_by_migration() -> None:
    db = Database.open(":memory:")
    tables = {
        r["name"]
        for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "queue" in tables


# --------------------------------------------------------------------------- #
# DedupIndex: the pre-search lookup, and that a poll builds it once
# --------------------------------------------------------------------------- #


def test_dedup_index_matches_isrc_before_title() -> None:
    db = Database.open(":memory:")
    by_isrc = db.upsert_track(
        content_hash="a", filepath="/a.flac", artist="Bicep", title="Glue", isrc="GB1"
    )
    db.upsert_track(content_hash="b", filepath="/b.flac", artist="Other", title="Song")

    index = DedupIndex(db)
    assert index.find_track("GB1", normalize_track_key("Anything", "Else")) == by_isrc
    assert index.find_track(None, normalize_track_key("bicep", "glue")) == by_isrc
    assert index.find_track("GB-NOPE", normalize_track_key("nobody", "nothing")) is None


def test_dedup_index_ignores_finished_queue_rows() -> None:
    db = Database.open(":memory:")
    live = db.enqueue_raw(
        source_channel=SourceChannel.CLI, raw_input="A - B",
        resolved_artist="A", resolved_title="B",
    )
    done = db.enqueue_raw(
        source_channel=SourceChannel.CLI, raw_input="C - D",
        resolved_artist="C", resolved_title="D",
    )
    db.set_queue_status(done, QueueStatus.DONE)

    index = DedupIndex(db)
    assert index.find_queued(None, normalize_track_key("A", "B")) == live
    # A finished request is not in flight, so it must not block a re-request.
    assert index.find_queued(None, normalize_track_key("C", "D")) is None


def test_dedup_index_sees_rows_added_during_a_poll() -> None:
    """Two identical tracks in one playlist must not both be queued."""
    db = Database.open(":memory:")
    index = DedupIndex(db)
    first = enqueue(db, "Bicep - Glue", index=index)
    second = enqueue(db, "bicep - glue", index=index)
    assert first.outcome == "queued"
    assert second.outcome == "duplicate" and second.queue_id == first.queue_id


def test_enqueue_without_an_index_still_dedups() -> None:
    """The single-shot CLI path builds a throwaway index; behavior is unchanged."""
    db = Database.open(":memory:")
    db.upsert_track(content_hash="a", filepath="/a.flac", artist="Bicep", title="Glue")
    assert enqueue(db, "Bicep - Glue").outcome == "duplicate"


def test_poll_scans_the_library_once_regardless_of_playlist_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regression guard: dedup must not re-scan per candidate track.

    This used to be O(playlist x library) — one full table load and a fresh
    normalization of every artist+title for each track in the feed.
    """
    db = Database.open(":memory:")
    for n in range(20):
        db.upsert_track(
            content_hash=f"h{n}", filepath=f"/{n}.flac", artist=f"Artist {n}", title="Song"
        )

    scans = {"tracks": 0, "queue": 0}
    real_tracks = Database.track_identities
    real_queue = Database.active_queue_identities

    def counted_tracks(self: Database) -> list[Identity]:
        scans["tracks"] += 1
        return real_tracks(self)

    def counted_queue(self: Database) -> list[Identity]:
        scans["queue"] += 1
        return real_queue(self)

    monkeypatch.setattr(Database, "track_identities", counted_tracks)
    monkeypatch.setattr(Database, "active_queue_identities", counted_queue)

    listing = [SpotifyTrack(artist=f"New {n}", title=f"Title {n}") for n in range(50)]

    def reader(_url: str, _secrets: Secrets) -> list[SpotifyTrack]:
        return listing

    entries = [WatchlistEntry(source="https://open.spotify.com/playlist/xyz")]
    summary = poll_playlists(db, entries, Secrets(), reader=reader)

    assert summary.queued == 50
    assert scans == {"tracks": 1, "queue": 1}, "dedup must snapshot once per poll"
