"""The library: ingest places tagged files, reconcile maintains them, dedup collapses.

The scope rule runs through every test here: only files in the ledger are ever
moved, weighed or deleted. A file selecta did not download is left byte-for-byte.
"""

from __future__ import annotations

from pathlib import Path

import mutagen
import pytest

from conftest import track, write_clip
from selecta.config import Settings
from selecta.db import Database, EventKind, Track, TrackStatus
from selecta.hashing import hash_file
from selecta.library import (
    dedup,
    ingest_tracks,
    quality_rank,
    reconcile,
    render_relative_path,
    staging_dir,
)


def _settings(tmp_path: Path, name_format: str = "{artist} - {title}") -> Settings:
    return Settings.model_validate(
        {"library": {"path": str(tmp_path / "lib"), "name_format": name_format}}
    )


def _row(db: Database, track_id: int) -> Track:
    row = db.get_track(track_id)
    assert row is not None
    return row


def _downloaded(
    db: Database, settings: Settings, title: str, *, freq: float = 220.0, **kw: object
) -> int:
    """A wanted track with a synthetic file sitting in the staging folder."""
    tid = db.add_wanted(track(title, **kw))  # type: ignore[arg-type]
    path = write_clip(staging_dir(settings) / "job" / f"peer_{title}.flac", freq=freq)
    db.record_download(tid, filepath=str(path), content_hash=hash_file(path), format="flac")
    return tid


def _ready(db: Database, settings: Settings, title: str, **kw: object) -> int:
    tid = _downloaded(db, settings, title, **kw)
    ingest_tracks(db, settings)
    return tid


@pytest.fixture
def db() -> Database:
    return Database.open(":memory:")


# --- naming -------------------------------------------------------------


def test_render_uses_every_artist_and_sanitizes(db: Database) -> None:
    tid = db.add_wanted(track('Glue: "Live"', artists=("AC/DC", "Bicep"), album="X"))
    rel = render_relative_path("{artist} - {title}", _row(db, tid))
    assert rel == Path("AC, DC, Bicep - Glue Live")


def test_render_supports_subfolders_and_empty_tokens(db: Database) -> None:
    tid = db.add_wanted(track("Glue", artists=("Bicep",), album=None))
    assert render_relative_path("{artist}/{title} - {album}", _row(db, tid)) == Path("Bicep/Glue")


# --- ingest -------------------------------------------------------------


def test_ingest_tags_places_and_marks_ready(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    tid = _downloaded(db, settings, "Glue", artists=("Bicep", "Hammer"), isrc="GB1")

    summary = ingest_tracks(db, settings)

    row = _row(db, tid)
    target = tmp_path / "lib" / "Bicep, Hammer - Glue.flac"
    assert summary.placed == 1 and row.status == TrackStatus.READY
    assert row.filepath == str(target) and target.exists()
    audio = mutagen.File(target)
    assert audio["ARTIST"] == ["Bicep, Hammer"] and audio["ISRC"] == ["GB1"]
    assert audio["SPOTIFY_TRACK_ID"] == [row.spotify_id]
    # Tagging rewrote the bytes: the stored hash is the placed file's.
    assert row.content_hash == hash_file(target)
    # The staging folder is cleaned up once empty.
    assert not staging_dir(settings).exists()


def test_ingest_steps_around_a_file_it_does_not_own(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    mine = write_clip(tmp_path / "lib" / "Artist - Glue.flac", freq=999.0)
    before = mine.read_bytes()
    tid = _downloaded(db, settings, "Glue")

    ingest_tracks(db, settings)

    assert mine.read_bytes() == before  # untouched, not overwritten, not tagged
    assert _row(db, tid).filepath == str(tmp_path / "lib" / "Artist - Glue (2).flac")


def test_ingest_requeues_a_download_that_vanished(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    tid = _downloaded(db, settings, "Glue")
    Path(_row(db, tid).filepath or "").unlink()
    ingest_tracks(db, settings)
    assert _row(db, tid).status == TrackStatus.WANTED


def test_a_failed_tag_write_leaves_the_track_for_next_time(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    tid = _downloaded(db, settings, "Glue")

    def broken(_path: Path, _values: object) -> None:
        raise OSError("disk full")

    summary = ingest_tracks(db, settings, tagger=broken)
    assert summary.failed == 1 and _row(db, tid).status == TrackStatus.DOWNLOADED
    assert ingest_tracks(db, settings).placed == 1  # resumes cleanly


def test_ingest_is_idempotent(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    _ready(db, settings, "Glue")
    assert ingest_tracks(db, settings).placed == 0


# --- reconcile ----------------------------------------------------------


def test_a_missing_file_still_in_a_playlist_is_wanted_again(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    tid = _ready(db, settings, "Glue")
    pid = db.upsert_playlist("spotify:playlist:p")
    db.add_membership(pid, tid)
    Path(_row(db, tid).filepath or "").unlink()

    result = reconcile(db)

    assert result.requeued == [tid] and _row(db, tid).status == TrackStatus.WANTED
    assert db.tracks_in_playlist(pid)  # membership kept: it downloads again


def test_a_missing_manual_track_is_wanted_again(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    tid = _ready(db, settings, "Glue")
    db.set_manual(tid)
    Path(_row(db, tid).filepath or "").unlink()
    assert reconcile(db).requeued == [tid]


def test_a_missing_file_nothing_wants_is_forgotten(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    tid = _ready(db, settings, "Glue")
    pid = db.upsert_playlist("spotify:playlist:p")
    db.add_membership(pid, tid)
    db.mark_membership_removed(pid, tid)
    Path(_row(db, tid).filepath or "").unlink()

    result = reconcile(db)

    assert result.forgotten == [tid] and db.get_track(tid) is None
    assert EventKind.TRACK_FORGOTTEN in {e.kind for e in db.events_since("1970")}


def test_reconcile_is_a_no_op_when_everything_is_there(tmp_path: Path, db: Database) -> None:
    _ready(db, _settings(tmp_path), "Glue")
    result = reconcile(db)
    assert result.requeued == [] and result.forgotten == []


# --- dedup --------------------------------------------------------------


def test_quality_rank_prefers_lossless_then_bitrate_then_size() -> None:
    assert quality_rank("flac") > quality_rank("mp3", bitrate_kbps=320, size=10**9)
    assert quality_rank("mp3", bitrate_kbps=320) > quality_rank("mp3", bitrate_kbps=256)


def test_dedup_collapses_one_recording_and_keeps_memberships(
    tmp_path: Path, db: Database
) -> None:
    settings = _settings(tmp_path)
    a = _ready(db, settings, "Glue", spotify_id="single", isrc="GB1", freq=300.0)
    b = _ready(db, settings, "Glue (Album)", spotify_id="album", isrc="GB1", freq=400.0)
    pa, pb = db.upsert_playlist("spotify:playlist:a"), db.upsert_playlist("spotify:playlist:b")
    db.add_membership(pa, a)
    db.add_membership(pb, b)

    result = dedup(db)

    assert len(result.removed) == 1 and len(result.files_deleted) == 1
    (keeper,) = db.all_tracks()
    assert {t.id for t in db.tracks_in_playlist(pa)} == {keeper.id}
    assert {t.id for t in db.tracks_in_playlist(pb)} == {keeper.id}
    assert len(list((tmp_path / "lib").glob("*.flac"))) == 1


def test_dedup_never_weighs_files_it_does_not_own(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    _ready(db, settings, "Glue")
    theirs = write_clip(tmp_path / "lib" / "Artist - Glue (my rip).flac", freq=900.0)
    result = dedup(db)
    assert result.removed == [] and theirs.exists()


def test_distinct_recordings_survive_dedup(tmp_path: Path, db: Database) -> None:
    settings = _settings(tmp_path)
    _ready(db, settings, "Glue", freq=300.0)
    _ready(db, settings, "Glue (Bicep Remix)", freq=400.0)
    assert dedup(db).removed == []
