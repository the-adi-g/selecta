"""Phase 2: schema/migrations, idempotent upserts, status transitions, queries."""

from __future__ import annotations

from pathlib import Path

import pytest

from selecta.db import Database, TrackStatus, connect, migrate


@pytest.fixture
def db() -> Database:
    return Database.open(":memory:")


def test_migrations_create_all_tables(db: Database) -> None:
    rows = db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    names = {r["name"] for r in rows}
    assert {
        "tracks",
        "analysis",
        "playlists",
        "playlist_tracks",
        "sync_runs",
        "schema_version",
    } <= names


def test_migrate_is_idempotent() -> None:
    conn = connect(":memory:")
    v1 = migrate(conn)
    v2 = migrate(conn)  # second call must be a no-op
    assert v1 == v2 >= 1


def test_upsert_is_idempotent_on_content_hash(db: Database) -> None:
    first = db.upsert_track(content_hash="abc", filepath="/a.flac", title="A")
    second = db.upsert_track(content_hash="abc", filepath="/moved/a.flac", title="A")
    assert first == second  # same row
    assert db.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
    # Mutable metadata updated (file moved); identity preserved.
    track = db.get_track(first)
    assert track is not None and track.filepath == "/moved/a.flac"


def test_upsert_does_not_demote_status(db: Database) -> None:
    tid = db.upsert_track(content_hash="h", filepath="/x.flac")
    db.set_status(tid, TrackStatus.ANALYZED)
    # Re-ingesting the same content must not reset status to 'downloaded'.
    db.upsert_track(content_hash="h", filepath="/x.flac")
    track = db.get_track(tid)
    assert track is not None and track.status == TrackStatus.ANALYZED.value


def test_status_transitions_and_counts(db: Database) -> None:
    a = db.upsert_track(content_hash="a", filepath="/a")
    b = db.upsert_track(content_hash="b", filepath="/b")
    db.set_status(a, TrackStatus.ANALYZED)
    assert {t.id for t in db.tracks_by_status(TrackStatus.DOWNLOADED)} == {b}
    assert {t.id for t in db.tracks_by_status(TrackStatus.ANALYZED)} == {a}
    counts = db.status_counts()
    assert counts == {"downloaded": 1, "analyzed": 1, "tagged": 0}


def test_record_and_get_analysis(db: Database) -> None:
    tid = db.upsert_track(content_hash="a", filepath="/a")
    db.record_analysis(tid, analyzer_version="1", bpm=128.0, camelot="8A", energy=7)
    got = db.get_analysis(tid)
    assert got is not None
    assert got.bpm == 128.0 and got.camelot == "8A" and got.energy == 7
    # One row per track; re-recording replaces.
    db.record_analysis(tid, analyzer_version="1", bpm=130.0, energy=8)
    again = db.get_analysis(tid)
    assert again is not None and again.bpm == 130.0
    assert db.conn.execute("SELECT COUNT(*) FROM analysis").fetchone()[0] == 1


def test_needs_analysis_picks_downloaded_and_stale(db: Database) -> None:
    fresh = db.upsert_track(content_hash="fresh", filepath="/f")
    db.set_status(fresh, TrackStatus.ANALYZED)
    db.record_analysis(fresh, analyzer_version="2")

    stale = db.upsert_track(content_hash="stale", filepath="/s")
    db.set_status(stale, TrackStatus.ANALYZED)
    db.record_analysis(stale, analyzer_version="1")  # older version

    downloaded = db.upsert_track(content_hash="dl", filepath="/d")

    ids = {t.id for t in db.tracks_needing_analysis(analyzer_version="2")}
    assert ids == {stale, downloaded}  # fresh is up to date


def test_playlist_membership_many_to_many(db: Database) -> None:
    p1 = db.upsert_playlist("spotify://1", "One")
    p2 = db.upsert_playlist("spotify://2", "Two")
    t = db.upsert_track(content_hash="t", filepath="/t")
    db.add_membership(p1, t)
    db.add_membership(p2, t)
    db.add_membership(p1, t)  # idempotent
    assert [tr.id for tr in db.tracks_in_playlist(p1)] == [t]
    assert db.conn.execute("SELECT COUNT(*) FROM playlist_tracks").fetchone()[0] == 2


def test_upsert_playlist_is_idempotent_on_source(db: Database) -> None:
    a = db.upsert_playlist("spotify://x")
    b = db.upsert_playlist("spotify://x", "Named")
    assert a == b


def test_sync_run_lifecycle(db: Database) -> None:
    run_id = db.start_sync_run()
    db.finish_sync_run(run_id, added=3, failed=1)
    last = db.last_sync_run()
    assert last is not None
    assert last.id == run_id and last.added == 3 and last.failed == 1
    assert last.finished_at is not None


def test_foreign_key_cascade_on_track_delete(db: Database) -> None:
    tid = db.upsert_track(content_hash="a", filepath="/a")
    db.record_analysis(tid, analyzer_version="1", bpm=120.0)
    db.conn.execute("DELETE FROM tracks WHERE id = ?", (tid,))
    db.conn.commit()
    assert db.get_analysis(tid) is None  # cascaded


def test_on_disk_db_creates_parent_dir(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "pipeline.db"
    with Database.open(db_path) as database:
        database.upsert_track(content_hash="a", filepath="/a")
    assert db_path.exists()


def test_energy_scale_migration_collapses_legacy_values() -> None:
    # Simulate a pre-m6 database: insert a 1-10 energy, then re-run migrate.
    from selecta.db import _MIGRATIONS, connect, migrate

    conn = connect(":memory:")
    for fn in _MIGRATIONS[:5]:
        fn(conn)
    conn.execute("INSERT INTO tracks (content_hash, filepath, status, added_at) "
                 "VALUES ('h', '/a.flac', 'analyzed', 'now')")
    conn.execute("INSERT INTO analysis (track_id, analyzer_version, energy, analyzed_at) "
                 "VALUES (1, '1', 9, 'now')")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version (version) VALUES (5)")
    migrate(conn)
    assert conn.execute("SELECT energy FROM analysis").fetchone()[0] == 5


def test_migrations_registered_in_numeric_order() -> None:
    # The registry is definition-ordered and index == schema version, so a
    # migration defined out of order re-runs an old step on existing DBs.
    from selecta.db import _MIGRATIONS

    names = [fn.__name__ for fn in _MIGRATIONS]
    assert names == sorted(names), names
