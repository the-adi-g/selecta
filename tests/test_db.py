"""Phase 2: schema/migrations, idempotent upserts, status transitions, queries."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from selecta.db import _MIGRATIONS, Database, TrackStatus, connect, migrate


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
        "events",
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
    db.record_analysis(tid, analyzer_version="1", bpm=128.0, camelot="8A", genre="House")
    got = db.get_analysis(tid)
    assert got is not None
    assert got.bpm == 128.0 and got.camelot == "8A" and got.genre == "House"
    # One row per track; re-recording replaces.
    db.record_analysis(tid, analyzer_version="1", bpm=130.0)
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


def test_migrations_drop_the_retired_analysis_columns() -> None:
    """energy/mood/danceability are gone; a legacy database must land there too."""
    from selecta.db import _MIGRATIONS, connect, migrate

    conn = connect(":memory:")
    for step in _MIGRATIONS[:5]:
        step.apply(conn)
    conn.execute("INSERT INTO tracks (content_hash, filepath, status, added_at) "
                 "VALUES ('h', '/a.flac', 'analyzed', 'now')")
    conn.execute("INSERT INTO analysis (track_id, analyzer_version, energy, analyzed_at) "
                 "VALUES (1, '1', 9, 'now')")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version (version) VALUES (5)")
    migrate(conn)

    columns = {r[1] for r in conn.execute("PRAGMA table_info(analysis)")}
    assert not columns & {"energy", "mood", "danceability"}
    # The row itself survives — only the columns went.
    assert conn.execute("SELECT COUNT(*) FROM analysis").fetchone()[0] == 1


def test_channel_migration_backfills_sync() -> None:
    # A pre-m7 database's existing tracks must come out with channel='sync'.
    from selecta.db import _MIGRATIONS, connect, migrate

    conn = connect(":memory:")
    for step in _MIGRATIONS[:6]:
        step.apply(conn)
    conn.execute("INSERT INTO tracks (content_hash, filepath, status, added_at) "
                 "VALUES ('h', '/a.flac', 'tagged', 'now')")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version (version) VALUES (6)")
    migrate(conn)
    assert conn.execute("SELECT channel FROM tracks").fetchone()[0] == "sync"


def test_upsert_preserves_channel_on_conflict(db: Database) -> None:
    from selecta.db import SourceChannel

    track_id = db.upsert_track(content_hash="c1", filepath="/a.flac",
                               channel=SourceChannel.IMPORT)
    db.upsert_track(content_hash="c1", filepath="/b.flac", channel=SourceChannel.SYNC)
    track = db.get_track(track_id)
    assert track is not None and track.channel == "import"


def test_upsert_emits_single_track_added_event(db: Database) -> None:
    from selecta.db import EventKind

    db.upsert_track(content_hash="e1", filepath="/a.flac", title="Glue", artist="Bicep")
    db.upsert_track(content_hash="e1", filepath="/a.flac", title="Glue", artist="Bicep")
    events = db.events_since("1970")
    added = [e for e in events if e.kind == EventKind.TRACK_ADDED.value]
    assert len(added) == 1
    assert added[0].title == "Glue" and added[0].artist == "Bicep"
    assert added[0].detail == "channel=sync"


def test_record_event_roundtrip(db: Database) -> None:
    from selecta.db import EventKind

    db.record_event(EventKind.TRACK_FORGOTTEN, track_id=99, title="Gone", detail="/x.flac")
    db.conn.commit()
    events = db.events_since("1970")
    assert len(events) == 1
    ev = events[0]
    assert ev.kind == "track_forgotten" and ev.track_id == 99 and ev.detail == "/x.flac"
    assert db.events_since("9999") == []


def test_migrations_registered_in_numeric_order() -> None:
    # The registry is definition-ordered and index == schema version, so a
    # migration defined out of order re-runs an old step on existing DBs.
    from selecta.db import _MIGRATIONS

    names = [step.name for step in _MIGRATIONS]
    assert names == sorted(names), names


# --------------------------------------------------------------------------- #
# Connection pragmas + batched writes
# --------------------------------------------------------------------------- #


def test_on_disk_connection_uses_wal_and_a_busy_timeout(tmp_path: Path) -> None:
    """WAL + a busy timeout let a scheduled run and a manual CLI call coexist."""
    conn = connect(tmp_path / "pipeline.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] > 0
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


def test_memory_connection_skips_wal(tmp_path: Path) -> None:
    # WAL needs a file; :memory: must not be asked for it.
    conn = connect(":memory:")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "memory"
    conn.close()


def test_batch_commits_once_at_the_end(tmp_path: Path) -> None:
    db = Database.open(tmp_path / "p.db")
    reader = connect(tmp_path / "p.db")
    with db.batch():
        db.upsert_track(content_hash="a", filepath="/a.flac")
        db.upsert_track(content_hash="b", filepath="/b.flac")
        # Uncommitted: a separate connection must not see the rows yet.
        assert reader.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 0
    assert reader.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 2
    reader.close()
    db.close()


def test_batch_rolls_back_on_error(tmp_path: Path) -> None:
    db = Database.open(tmp_path / "p.db")
    db.upsert_track(content_hash="keep", filepath="/keep.flac")
    with pytest.raises(RuntimeError):
        with db.batch():
            db.upsert_track(content_hash="dropped", filepath="/dropped.flac")
            raise RuntimeError("boom")
    assert db.get_track_by_hash("dropped") is None
    assert db.get_track_by_hash("keep") is not None
    db.close()


def test_batch_nests_without_committing_early(tmp_path: Path) -> None:
    """poll_playlists batches around enqueue, which may batch again."""
    db = Database.open(tmp_path / "p.db")
    reader = connect(tmp_path / "p.db")
    with db.batch():
        with db.batch():
            db.upsert_track(content_hash="a", filepath="/a.flac")
        # The inner block must not have committed — the outer one owns it.
        assert reader.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 0
    assert reader.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
    reader.close()
    db.close()


def test_writes_commit_immediately_outside_a_batch(tmp_path: Path) -> None:
    """Per-write durability stays the default; batching is opt-in."""
    db = Database.open(tmp_path / "p.db")
    reader = connect(tmp_path / "p.db")
    db.upsert_track(content_hash="a", filepath="/a.flac")
    assert reader.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
    reader.close()
    db.close()


# --------------------------------------------------------------------------- #
# Migration atomicity
# --------------------------------------------------------------------------- #


def test_a_failing_migration_leaves_no_half_applied_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure this guards: a partially-applied migration, unrecoverable.

    executescript() commits each statement as it goes, so a script that died
    halfway left its earlier statements on disk while schema_version stayed
    behind. The next run replayed the migration from the top and hit "duplicate
    column name" — forever, with no way out but hand-editing the database.
    """
    import selecta.db as db_module

    good = db_module._Migration(
        name="_m9001_good", statements=("CREATE TABLE first_step (id INTEGER)",)
    )
    broken = db_module._Migration(
        name="_m9002_broken",
        statements=(
            "ALTER TABLE first_step ADD COLUMN partly TEXT",
            "THIS IS NOT SQL",  # fails after the column was added
        ),
    )
    monkeypatch.setattr(db_module, "_MIGRATIONS", [good, broken])

    path = tmp_path / "p.db"
    conn = connect(path)
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn)

    version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
    assert version == 1, "only the migration that completed may be recorded"
    columns = {row[1] for row in conn.execute("PRAGMA table_info(first_step)")}
    assert columns == {"id"}, "the failed migration's first statement was rolled back"
    conn.close()

    # And because nothing half-landed, a fixed migration applies cleanly.
    fixed = db_module._Migration(
        name="_m9002_broken", statements=("ALTER TABLE first_step ADD COLUMN partly TEXT",)
    )
    monkeypatch.setattr(db_module, "_MIGRATIONS", [good, fixed])
    retried = connect(path)
    assert migrate(retried) == 2
    columns = {row[1] for row in retried.execute("PRAGMA table_info(first_step)")}
    assert columns == {"id", "partly"}
    retried.close()


def test_every_migration_statement_is_a_single_statement() -> None:
    """A multi-statement string would need executescript, which breaks atomicity."""
    for step in _MIGRATIONS:
        for statement in step.statements:
            assert statement.strip().rstrip(";").count(";") == 0, (step.name, statement)
