"""End to end: playlists in, tagged deduplicated files out — with fakes for the network.

These are the behaviours the tool exists for: download each recording once,
maintain what it downloaded, ignore everything it didn't, and do nothing at
all when nothing changed.
"""

from __future__ import annotations

from pathlib import Path

import mutagen

from conftest import FakeSockseek, FakeSpotify, make_context, track, write_clip
from selecta.config import Secrets
from selecta.db import Database, TrackStatus
from selecta.pipeline import SkipReason, dedup_step, ingest_step, sync_step
from selecta.spotify import Playlist, SpotifyError

A = "https://open.spotify.com/playlist/a"
B = "https://open.spotify.com/playlist/b"


def _library(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "lib").glob("*.flac"))


def test_a_sync_downloads_tags_and_files_every_new_track(tmp_path: Path) -> None:
    glue = track("Glue", artists=("Bicep",), isrc="GB1")
    shared = track("Atlas", artists=("Bicep",))
    runner = FakeSockseek()
    ctx = make_context(
        tmp_path,
        playlists={A: Playlist("A", [glue, shared]), B: Playlist("B", [shared])},
        runner=runner,
    )
    db = Database.open(":memory:")

    result = sync_step(db, ctx)

    assert result.poll is not None and result.poll.new == 2
    assert len(runner.calls) == 1  # one sockseek run for every playlist
    assert sorted(r["Title"] for r in runner.requests[0]) == ["Atlas", "Glue"]  # Atlas once
    assert _library(tmp_path) == ["Bicep - Atlas.flac", "Bicep - Glue.flac"]
    assert all(t.status == TrackStatus.READY for t in db.all_tracks())
    tags = mutagen.File(tmp_path / "lib" / "Bicep - Glue.flac")
    assert tags["TITLE"] == ["Glue"] and tags["ISRC"] == ["GB1"]


def test_rerunning_with_nothing_new_does_nothing(tmp_path: Path) -> None:
    runner = FakeSockseek()
    ctx = make_context(tmp_path, playlists={A: Playlist("A", [track("Glue")])}, runner=runner)
    db = Database.open(":memory:")
    sync_step(db, ctx)
    before = {p: p.stat().st_mtime_ns for p in (tmp_path / "lib").rglob("*")}

    result = sync_step(db, ctx)

    assert len(runner.calls) == 1  # no second sockseek run
    assert result.download is None and result.ingest is not None and result.ingest.placed == 0
    assert {p: p.stat().st_mtime_ns for p in (tmp_path / "lib").rglob("*")} == before
    assert dedup_step(db).removed == []


def test_files_selecta_did_not_download_are_ignored(tmp_path: Path) -> None:
    ctx = make_context(tmp_path, playlists={A: Playlist("A", [track("Glue")])})
    theirs = write_clip(tmp_path / "lib" / "Somebody - Something.flac", freq=777.0)
    same_name = write_clip(tmp_path / "lib" / "Artist - Glue.flac", freq=888.0)
    snapshot = {p: p.read_bytes() for p in (theirs, same_name)}
    db = Database.open(":memory:")

    sync_step(db, ctx)
    dedup_step(db)

    assert {p: p.read_bytes() for p in snapshot} == snapshot
    owned = {t.filepath for t in db.all_tracks()}
    assert owned == {str(tmp_path / "lib" / "Artist - Glue (2).flac")}


def test_a_deleted_file_is_downloaded_again_while_its_playlist_lists_it(tmp_path: Path) -> None:
    runner = FakeSockseek()
    ctx = make_context(tmp_path, playlists={A: Playlist("A", [track("Glue")])}, runner=runner)
    db = Database.open(":memory:")
    sync_step(db, ctx)
    (tmp_path / "lib" / "Artist - Glue.flac").unlink()

    result = sync_step(db, ctx)

    assert result.reconcile.requeued
    assert len(runner.calls) == 2
    assert _library(tmp_path) == ["Artist - Glue.flac"]


def test_a_track_soulseek_lacks_is_retried_on_the_next_run(tmp_path: Path) -> None:
    playlists = {A: Playlist("A", [track("Glue"), track("Rare")])}
    db = Database.open(":memory:")
    first = FakeSockseek(missing={"Rare"})
    sync_step(db, make_context(tmp_path, playlists=playlists, runner=first))
    assert [t.title for t in db.missed_tracks()] == ["Rare"]

    retry = FakeSockseek()
    sync_step(db, make_context(tmp_path, playlists=playlists, runner=retry))

    assert [r["Title"] for r in retry.requests[0]] == ["Rare"]  # only what's missing
    assert db.missed_tracks() == []


def test_downloads_wait_for_soulseek_credentials(tmp_path: Path) -> None:
    runner = FakeSockseek()
    ctx = make_context(
        tmp_path, playlists={A: Playlist("A", [track("Glue")])}, runner=runner, secrets=Secrets()
    )
    db = Database.open(":memory:")
    result = sync_step(db, ctx)
    assert result.download_skipped is SkipReason.NO_SOULSEEK_CREDENTIALS and runner.calls == []
    assert db.tracks_by_status(TrackStatus.WANTED)


def test_spotify_being_down_still_downloads_what_was_already_wanted(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    db.add_wanted(track("Glue"))

    def down(_secrets: Secrets) -> FakeSpotify:
        raise SpotifyError("Spotify needs a one-time login")

    ctx = make_context(tmp_path, playlists={A: Playlist("A", [])})
    from dataclasses import replace

    result = sync_step(db, replace(ctx, spotify=down))
    assert result.poll_skipped is SkipReason.NO_SPOTIFY and "login" in (result.poll_error or "")
    assert result.download is not None and result.download.downloaded == 1


def test_an_empty_watchlist_says_so(tmp_path: Path) -> None:
    result = sync_step(Database.open(":memory:"), make_context(tmp_path))
    assert result.poll_skipped is SkipReason.EMPTY_WATCHLIST and result.download is None


def test_ingest_step_resumes_a_stopped_run(tmp_path: Path) -> None:
    ctx = make_context(tmp_path, playlists={A: Playlist("A", [track("Glue")])})
    db = Database.open(":memory:")
    tid = db.add_wanted(track("Glue"))
    path = write_clip(tmp_path / "lib" / ".incoming" / "x.flac")
    from selecta.hashing import hash_file

    db.record_download(tid, filepath=str(path), content_hash=hash_file(path), format="flac")
    assert ingest_step(db, ctx).placed == 1
    assert db.get_track(tid).status == TrackStatus.READY  # type: ignore[union-attr]
