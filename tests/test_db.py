"""The ledger: schema, lifecycle transitions, memberships, and their history."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import track
from selecta.db import Database, EventKind, SchemaError, TrackStatus, connect, migrate


@pytest.fixture
def db() -> Database:
    return Database.open(":memory:")


def _kinds(db: Database) -> list[str]:
    return [e.kind for e in db.events_since("1970")]


def test_migrations_create_all_tables(db: Database) -> None:
    names = {
        r["name"]
        for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"tracks", "playlists", "playlist_tracks", "sync_runs", "events"} <= names


def test_migrate_is_idempotent() -> None:
    conn = connect(":memory:")
    assert migrate(conn) == migrate(conn) >= 1


def test_a_database_from_the_old_schema_is_refused() -> None:
    conn = connect(":memory:")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version (version) VALUES (9)")
    conn.commit()
    with pytest.raises(SchemaError, match="pipeline.db"):
        Database(conn)


def test_on_disk_db_creates_parent_dir(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "pipeline.db"
    with Database.open(path) as database:
        database.add_wanted(track("Glue"))
    assert path.exists()


def test_add_wanted_stores_the_spotify_metadata(db: Database) -> None:
    tid = db.add_wanted(
        track("Glue", artists=("Bicep", "Hammer"), spotify_id="s1", isrc="GB1", album="Bicep")
    )
    row = db.get_track(tid)
    assert row is not None
    assert (row.spotify_id, row.artist, row.artists, row.title) == (
        "s1", "Bicep", "Bicep, Hammer", "Glue"
    )
    assert row.album == "Bicep" and row.isrc == "GB1" and row.duration_ms == 200_000
    assert row.status == TrackStatus.WANTED and not row.manual


def test_a_spotify_id_is_one_row(db: Database) -> None:
    db.add_wanted(track("Glue", spotify_id="s1"))
    with pytest.raises(Exception, match="UNIQUE"):
        db.add_wanted(track("Glue", spotify_id="s1"))


def test_download_then_ready_records_one_added_event(db: Database) -> None:
    tid = db.add_wanted(track("Glue"))
    db.record_attempt(tid, "no matching results")
    assert db.record_download(tid, filepath="/in/a.flac", content_hash="h1", format="flac")
    row = db.get_track(tid)
    assert row is not None and row.status == TrackStatus.DOWNLOADED and row.note is None
    db.mark_ready(tid, filepath="/lib/a.flac", content_hash="h2")
    row = db.get_track(tid)
    assert row is not None and row.status == TrackStatus.READY and row.content_hash == "h2"
    assert _kinds(db) == [EventKind.TRACK_ADDED]


def test_record_download_refuses_bytes_another_track_owns(db: Database) -> None:
    a = db.add_wanted(track("A"))
    b = db.add_wanted(track("B"))
    assert db.record_download(a, filepath="/a", content_hash="same", format="flac")
    assert not db.record_download(b, filepath="/b", content_hash="same", format="flac")
    assert db.owner_of_hash("same").id == a  # type: ignore[union-attr]
    assert db.get_track(b).status == TrackStatus.WANTED  # type: ignore[union-attr]


def test_requeue_forgets_the_file(db: Database) -> None:
    tid = db.add_wanted(track("Glue"))
    db.record_download(tid, filepath="/a", content_hash="h", format="flac")
    db.mark_ready(tid, filepath="/a", content_hash="h")
    db.requeue(tid, "file went missing")
    row = db.get_track(tid)
    assert row is not None and row.status == TrackStatus.WANTED
    assert row.filepath is None and row.content_hash is None and row.note == "file went missing"
    assert EventKind.TRACK_REQUEUED in _kinds(db)


def test_missed_tracks_are_wanted_rows_with_attempts(db: Database) -> None:
    db.add_wanted(track("Untried"))
    tried = db.add_wanted(track("Tried"))
    db.record_attempt(tried, "no search results")
    assert [t.id for t in db.missed_tracks()] == [tried]


def test_membership_events_fire_only_on_change(db: Database) -> None:
    pid = db.upsert_playlist("spotify:playlist:p", "Warmup")
    tid = db.add_wanted(track("Glue"))
    db.add_membership(pid, tid)
    db.add_membership(pid, tid)  # re-asserted by every poll: no new event
    db.mark_membership_removed(pid, tid)
    db.mark_membership_removed(pid, tid)
    db.add_membership(pid, tid)  # back again
    assert _kinds(db) == [
        EventKind.MEMBERSHIP_ADDED, EventKind.MEMBERSHIP_REMOVED, EventKind.MEMBERSHIP_ADDED
    ]
    assert all(e.detail == "Warmup" for e in db.events_since("1970"))


def test_drop_unwanted_keeps_files_and_manual_requests(db: Database) -> None:
    pid = db.upsert_playlist("spotify:playlist:p")
    listed = db.add_wanted(track("Listed"))
    db.add_membership(pid, listed)
    dropped = db.add_wanted(track("Dropped"))
    db.add_membership(pid, dropped)
    db.mark_membership_removed(pid, dropped)
    manual = db.add_wanted(track("Manual"), manual=True)
    have = db.add_wanted(track("Have"))
    db.record_download(have, filepath="/h", content_hash="h", format="flac")

    assert db.drop_unwanted() == 1
    assert {t.id for t in db.all_tracks()} == {listed, manual, have}


def test_prunable_tracks_are_dropped_everywhere_and_not_manual(db: Database) -> None:
    a = db.upsert_playlist("spotify:playlist:a")
    b = db.upsert_playlist("spotify:playlist:b")

    def downloaded(title: str, *, manual: bool = False) -> int:
        tid = db.add_wanted(track(title), manual=manual)
        db.record_download(tid, filepath=f"/{title}", content_hash=title, format="flac")
        db.mark_ready(tid, filepath=f"/{title}", content_hash=title)
        return tid

    gone = downloaded("Gone")
    db.add_membership(a, gone)
    db.mark_membership_removed(a, gone)
    still = downloaded("Still")  # dropped by a, but b still lists it
    db.add_membership(a, still)
    db.add_membership(b, still)
    db.mark_membership_removed(a, still)
    manual = downloaded("Manual", manual=True)
    db.add_membership(a, manual)
    db.mark_membership_removed(a, manual)

    assert [t.id for t in db.prunable_tracks()] == [gone]
    assert {t.title for _name, t in db.stale_memberships()} == {"Gone", "Still", "Manual"}
    assert db.is_wanted_by_anyone(still) and db.is_wanted_by_anyone(manual)
    assert not db.is_wanted_by_anyone(gone)


def test_deleting_a_track_cascades_memberships(db: Database) -> None:
    pid = db.upsert_playlist("spotify:playlist:p")
    tid = db.add_wanted(track("Glue"))
    db.add_membership(pid, tid)
    db.delete_track(tid)
    assert db.tracks_in_playlist(pid) == []


def test_find_playlist_by_source_or_unique_name(db: Database) -> None:
    pid = db.upsert_playlist("spotify:playlist:p", "Warmup ")
    assert db.find_playlist("spotify:playlist:p") == (pid, "Warmup ")
    assert db.find_playlist("warmup") == (pid, "Warmup ")
    db.upsert_playlist("spotify:playlist:q", "warmup")
    assert db.find_playlist("warmup") is None  # ambiguous: never guess


def test_sync_runs_round_trip(db: Database) -> None:
    run = db.start_sync_run()
    db.finish_sync_run(run, added=3, failed=1)
    last = db.last_sync_run()
    assert last is not None and (last.added, last.failed) == (3, 1) and last.finished_at
