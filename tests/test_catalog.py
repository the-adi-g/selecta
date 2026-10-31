"""The catalog: Spotify listings become wanted tracks, deduplicated before search."""

from __future__ import annotations

import pytest

from conftest import FakeSpotify, track
from selecta.catalog import enqueue, normalize_track_key, poll_playlists
from selecta.config import WatchlistEntry
from selecta.db import Database, TrackStatus
from selecta.spotify import Playlist, SpotifyError

A = "https://open.spotify.com/playlist/a"
B = "https://open.spotify.com/playlist/b"


@pytest.fixture
def db() -> Database:
    return Database.open(":memory:")


def _entries(*refs: str) -> list[WatchlistEntry]:
    return [WatchlistEntry(source=ref) for ref in refs]


def test_normalize_track_key_ignores_case_and_punctuation_but_not_remixes() -> None:
    assert normalize_track_key("Bicep", "Glue!") == normalize_track_key("bicep", "glue")
    assert normalize_track_key("Bicep", "Glue") != normalize_track_key("Bicep", "Glue (Remix)")


def test_poll_wants_every_new_track_with_its_metadata(db: Database) -> None:
    glue = track("Glue", isrc="GB1")
    api = FakeSpotify({A: Playlist("Warmup", [glue, track("Atlas")])})

    summary = poll_playlists(db, _entries(A), api)

    assert (summary.playlists, summary.new, summary.matched) == (1, 2, 0)
    rows = db.tracks_by_status(TrackStatus.WANTED)
    assert {r.spotify_id for r in rows} >= {glue.spotify_id}
    pid, name = db.find_playlist(A)  # type: ignore[misc]
    assert name == "Warmup" and len(db.tracks_in_playlist(pid)) == 2


def test_the_same_song_in_two_playlists_is_one_row(db: Database) -> None:
    glue = track("Glue")
    api = FakeSpotify({A: Playlist("A", [glue]), B: Playlist("B", [glue])})
    summary = poll_playlists(db, _entries(A, B), api)
    assert summary.new == 1 and summary.matched == 1
    (row,) = db.all_tracks()
    for ref in (A, B):
        pid, _ = db.find_playlist(ref)  # type: ignore[misc]
        assert [t.id for t in db.tracks_in_playlist(pid)] == [row.id]


def _held_and_relisted(db: Database, original, other) -> None:
    poll_playlists(db, _entries(A), FakeSpotify({A: Playlist("A", [original])}))
    summary = poll_playlists(db, _entries(B), FakeSpotify({B: Playlist("B", [other])}))
    assert summary.new == 0 and summary.matched == 1
    assert len(db.all_tracks()) == 1


def test_another_spotify_id_with_the_same_isrc_is_matched(db: Database) -> None:
    # A single and its album cut: different ids and titles, one recording.
    _held_and_relisted(
        db, track("Glue", isrc="GB1"), track("Glue (Original Mix)", spotify_id="x", isrc="GB1")
    )


def test_artist_and_title_match_when_there_is_no_isrc(db: Database) -> None:
    # Only the primary artist counts: featured artists are spelled inconsistently.
    _held_and_relisted(
        db, track("Glue", artists=("Bicep",)),
        track("glue", artists=("BICEP", "Someone Else"), spotify_id="x"),
    )


def test_a_key_match_backfills_the_isrc(db: Database) -> None:
    poll_playlists(db, _entries(A), FakeSpotify({A: Playlist("A", [track("Glue")])}))
    again = track("Glue", spotify_id="other", isrc="GB1")
    poll_playlists(db, _entries(B), FakeSpotify({B: Playlist("B", [again])}))
    (row,) = db.all_tracks()
    assert row.isrc == "GB1"


def test_repolling_is_a_no_op(db: Database) -> None:
    api = FakeSpotify({A: Playlist("A", [track("Glue"), track("Atlas")])})
    poll_playlists(db, _entries(A), api)
    events = len(db.events_since("1970"))
    summary = poll_playlists(db, _entries(A), api)
    assert summary.new == 0 and summary.matched == 2 and summary.removed == 0
    assert len(db.events_since("1970")) == events


def test_a_track_leaving_the_playlist_is_marked_and_unwanted_dropped(db: Database) -> None:
    glue, atlas = track("Glue"), track("Atlas")
    poll_playlists(db, _entries(A), FakeSpotify({A: Playlist("A", [glue, atlas])}))
    have = next(t for t in db.all_tracks() if t.title == "Atlas")
    db.record_download(have.id, filepath="/atlas.flac", content_hash="h", format="flac")

    summary = poll_playlists(db, _entries(A), FakeSpotify({A: Playlist("A", [])}))

    assert summary.removed == 2
    # Glue was never found: nothing on disk to keep, so it is no longer wanted.
    # Atlas has a file: it stays, flagged as dropped.
    assert [t.title for t in db.all_tracks()] == ["Atlas"]


def test_an_unreadable_playlist_is_skipped_with_memberships_intact(db: Database) -> None:
    poll_playlists(db, _entries(A), FakeSpotify({A: Playlist("A", [track("Glue")])}))
    summary = poll_playlists(db, _entries(A), FakeSpotify({}))  # every read 404s
    assert summary.skipped == 1 and summary.removed == 0
    pid, _ = db.find_playlist(A)  # type: ignore[misc]
    assert len(db.tracks_in_playlist(pid, active_only=True)) == 1


def test_the_watchlist_name_wins_over_spotify(db: Database) -> None:
    api = FakeSpotify({A: Playlist("Spotify Name", [])})
    poll_playlists(db, [WatchlistEntry(source=A, name="Mine")], api)
    assert db.find_playlist(A)[1] == "Mine"  # type: ignore[index]


def test_enqueue_a_track_link_wants_it_manually(db: Database) -> None:
    glue = track("Glue")
    link = "https://open.spotify.com/track/xyz"
    result = enqueue(db, link, FakeSpotify(tracks={link: glue}))
    assert result.outcome == "queued"
    assert result.track.spotify_id == glue.spotify_id and result.track.manual


def test_enqueue_a_query_goes_through_spotify_search(db: Database) -> None:
    glue = track("Glue", artists=("Bicep",))
    result = enqueue(db, "bicep glue", FakeSpotify(search={"bicep glue": glue}))
    assert result.outcome == "queued" and result.track.label == "Bicep - Glue"


def test_enqueue_something_already_held_marks_it_manual(db: Database) -> None:
    glue = track("Glue")
    poll_playlists(db, _entries(A), FakeSpotify({A: Playlist("A", [glue])}))
    result = enqueue(db, "glue", FakeSpotify(search={"glue": glue}))
    assert result.outcome == "duplicate" and result.track.manual
    assert len(db.all_tracks()) == 1


def test_enqueue_with_no_search_hit_raises(db: Database) -> None:
    with pytest.raises(SpotifyError, match="no track"):
        enqueue(db, "nothing like this", FakeSpotify())
