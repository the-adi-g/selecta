"""Feeds: source resolution, local .txt lists, and poll integration."""

from __future__ import annotations

from pathlib import Path

import pytest

from selecta.config import Secrets, WatchlistEntry
from selecta.db import Database, SourceChannel
from selecta.feeds import (
    FeedError,
    FeedKind,
    canonical_source,
    is_downloadable_source,
    is_feed_source,
    read_txt_feed,
    resolve_feed,
)
from selecta.queue import poll_playlists
from selecta.spotify import SpotifyTrack

PLAYLIST_URL = "https://open.spotify.com/playlist/p1"


def test_resolve_spotify_playlist() -> None:
    feed = resolve_feed(PLAYLIST_URL)
    assert feed is not None and feed.kind is FeedKind.SPOTIFY_PLAYLIST
    assert feed.channel is SourceChannel.SPOTIFY_POLL
    assert is_downloadable_source(PLAYLIST_URL)  # sockseek handles these itself


def test_resolve_txt(tmp_path: Path) -> None:
    lst = tmp_path / "wedding.txt"
    lst.write_text("Bicep - Glue\n", encoding="utf-8")
    feed = resolve_feed(str(lst))
    assert feed is not None and feed.kind is FeedKind.LOCAL_TXT
    assert feed.default_name == "wedding"
    assert feed.channel is SourceChannel.TXT_POLL
    assert not is_downloadable_source(str(lst))  # poll-only, never a sockseek input


def test_loose_query_is_not_a_feed() -> None:
    assert resolve_feed("Bicep - Glue") is None
    assert not is_feed_source("Bicep - Glue")
    assert is_downloadable_source("Bicep - Glue")


def test_canonical_source_absolutizes_txt(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "list.txt").write_text("x\n", encoding="utf-8")
    assert canonical_source("list.txt") == str(tmp_path / "list.txt")
    assert canonical_source(PLAYLIST_URL) == PLAYLIST_URL


def test_read_txt_feed_parses_lines(tmp_path: Path) -> None:
    lst = tmp_path / "l.txt"
    lst.write_text(
        "# warmup\n\nBicep - Glue\nOvermono – So U Kno\nJust A Title\n", encoding="utf-8"
    )
    tracks = read_txt_feed(lst)
    assert tracks[0] == SpotifyTrack(artist="Bicep", title="Glue")
    assert tracks[1].artist == "Overmono" and tracks[1].title == "So U Kno"
    assert tracks[2].artist == "" and tracks[2].title == "Just A Title"


def test_read_txt_feed_missing_file_raises() -> None:
    with pytest.raises(FeedError):
        read_txt_feed(Path("/nope/does-not-exist.txt"))


# --------------------------------------------------------------------------- #
# Poll integration
# --------------------------------------------------------------------------- #


def _poll(db: Database, path: Path) -> object:
    entry = WatchlistEntry(source=str(path), name=None)
    return poll_playlists(db, [entry], Secrets())


def test_poll_txt_enqueues_and_tracks_membership(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lst = tmp_path / "set.txt"
    lst.write_text("Bicep - Glue\nOvermono - So U Kno\n", encoding="utf-8")

    summary = _poll(db, lst)
    assert summary.playlists == 1 and summary.queued == 2

    # Idempotent: second poll queues nothing new.
    again = _poll(db, lst)
    assert again.queued == 0

    items = db.active_queue_items()
    assert {i.source_channel for i in items} == {SourceChannel.TXT_POLL.value}
    row = db.conn.execute("SELECT source, name FROM playlists").fetchone()
    assert row["source"] == str(lst) and row["name"] == "set"


def test_poll_txt_marks_removed_lines(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lst = tmp_path / "set.txt"
    lst.write_text("Bicep - Glue\n", encoding="utf-8")
    # The track is already local -> poll records membership as duplicate.
    tid = db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    _poll(db, lst)
    pid = db.upsert_playlist(str(lst))
    assert {t.id for t in db.tracks_in_playlist(pid)} == {tid}

    lst.write_text("# emptied\n", encoding="utf-8")
    _poll(db, lst)
    stale = db.stale_memberships()
    assert [(name, t.id) for name, t in stale] == [("set", tid)]


def test_poll_deleted_txt_skips_without_removing_memberships(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lst = tmp_path / "set.txt"
    lst.write_text("Bicep - Glue\n", encoding="utf-8")
    tid = db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    _poll(db, lst)

    lst.unlink()
    summary = _poll(db, lst)
    assert summary.skipped == 1 and summary.playlists == 0
    assert db.stale_memberships() == []  # membership untouched
    pid = db.upsert_playlist(str(lst))
    assert {t.id for t in db.tracks_in_playlist(pid)} == {tid}


def test_poll_mixed_watchlist_spotify_and_txt(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lst = tmp_path / "set.txt"
    lst.write_text("Overmono - So U Kno\n", encoding="utf-8")

    def fake_reader(source: str, secrets: Secrets) -> list[SpotifyTrack]:
        return [SpotifyTrack(artist="Bicep", title="Glue", uri="spotify:track:1")]

    entries = [
        WatchlistEntry(source=PLAYLIST_URL, name="Inbox"),
        WatchlistEntry(source=str(lst), name=None),
    ]
    summary = poll_playlists(db, entries, Secrets(), reader=fake_reader)
    assert summary.playlists == 2 and summary.queued == 2


# --------------------------------------------------------------------------- #
# Spotify liked / top feeds
# --------------------------------------------------------------------------- #


def test_resolve_liked_and_top_case_insensitive() -> None:
    liked = resolve_feed("spotify:liked")
    top = resolve_feed("SPOTIFY:TOP")
    assert liked is not None and liked.kind is FeedKind.SPOTIFY_LIKED
    assert liked.default_name == "Liked Songs"
    assert top is not None and top.kind is FeedKind.SPOTIFY_TOP
    assert top.default_name == "Top Tracks"
    assert not is_downloadable_source("spotify:liked")
    assert not is_downloadable_source("spotify:top")


def test_track_from_payload_shapes() -> None:
    from selecta.spotify import _track_from_payload

    full = {
        "name": "Glue",
        "artists": [{"name": "Bicep"}],
        "uri": "spotify:track:1",
        "external_ids": {"isrc": "GBX1"},
    }
    parsed = _track_from_payload(full)
    assert parsed == SpotifyTrack(artist="Bicep", title="Glue", uri="spotify:track:1",
                                  isrc="GBX1")
    assert _track_from_payload({"name": "No Artists", "artists": []}) is None
    assert _track_from_payload(None) is None


def test_raise_for_scope_maps_403() -> None:
    from selecta.spotify import SpotifyError, _raise_for_scope

    class Fake403(Exception):
        http_status = 403

    with pytest.raises(SpotifyError, match="user-library-read.*spotify-auth"):
        _raise_for_scope(Fake403("forbidden"), "spotify:liked", "user-library-read")

    with pytest.raises(SpotifyError, match="API error"):
        _raise_for_scope(RuntimeError("boom"), "spotify:liked", "user-library-read")


def test_liked_requires_refresh_token() -> None:
    from selecta.spotify import SpotifyError, read_liked_tracks

    with pytest.raises(SpotifyError, match="spotify-auth"):
        read_liked_tracks("spotify:liked", Secrets())


def test_poll_liked_feed_with_injected_reader(tmp_path: Path) -> None:

    from selecta.feeds import Feed

    db = Database.open(":memory:")

    def fake_liked(_secrets: Secrets) -> list[SpotifyTrack]:
        return [SpotifyTrack(artist="Bicep", title="Glue", uri="spotify:track:1")]

    def resolver(source: str) -> Feed | None:
        if source == "spotify:liked":
            return Feed(source=source, kind=FeedKind.SPOTIFY_LIKED,
                        default_name="Liked Songs",
                        channel=SourceChannel.SPOTIFY_POLL, read=fake_liked)
        return None

    entries = [WatchlistEntry(source="spotify:liked", name=None)]
    summary = poll_playlists(db, entries, Secrets(), resolver=resolver)
    assert summary.playlists == 1 and summary.queued == 1
    row = db.conn.execute("SELECT source, name FROM playlists").fetchone()
    assert row["source"] == "spotify:liked" and row["name"] == "Liked Songs"


def test_run_sync_skips_liked_and_top(tmp_path: Path) -> None:
    from selecta.config import Settings
    from selecta.sync import run_sync

    db = Database.open(":memory:")
    calls: list[list[str]] = []

    def runner(argv: list[str], *, cwd=None) -> int:
        calls.append(argv)
        return 0

    run_sync(
        db,
        settings=Settings.model_validate({"library": {"path": str(tmp_path / "lib")}}),
        entries=[WatchlistEntry(source="spotify:liked"), WatchlistEntry(source="spotify:top")],
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )
    assert calls == []
