"""Watchlist operations shared by the CLI and the web UI."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import track
from selecta.db import Database
from selecta.sources import SourceError, add_source, unwatch_source

SPOTIFY = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"


def test_add_source_normalises_and_counts(tmp_path: Path) -> None:
    added = add_source(tmp_path, SPOTIFY, name="Bangers")
    assert added.total == 1
    assert "37i9dQZF1DXcBWIGoYBM5M" in added.source


@pytest.mark.parametrize("source", ["bicep - glue", "mylist.txt", "spotify:track:x"])
def test_add_source_accepts_only_playlists(tmp_path: Path, source: str) -> None:
    with pytest.raises(SourceError, match="not a Spotify playlist"):
        add_source(tmp_path, source)


def test_unwatch_removes_the_entry_and_marks_memberships(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    added = add_source(tmp_path, SPOTIFY, name="Bangers")
    playlist_id = db.upsert_playlist(added.source, "Bangers")
    have = db.add_wanted(track("Glue"))
    db.record_download(have, filepath=str(tmp_path / "a.flac"), content_hash="h", format="flac")
    db.add_membership(playlist_id, have)
    never_found = db.add_wanted(track("Atlas"))
    db.add_membership(playlist_id, never_found)

    result = unwatch_source(db, tmp_path, "Bangers")  # by friendly name

    assert result.removed_from_watchlist is True
    assert result.marked == 2
    # The track never downloaded is no longer wanted; the one on disk stays.
    assert [t.title for t in db.all_tracks()] == ["Glue"]


def test_unwatch_a_source_never_polled_still_unwatches(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    add_source(tmp_path, SPOTIFY, name="Bangers")

    result = unwatch_source(db, tmp_path, SPOTIFY)

    assert result.removed_from_watchlist is True
    assert result.display is None and result.marked == 0


def test_unwatch_unknown_source_raises(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    with pytest.raises(SourceError, match="matches nothing"):
        unwatch_source(db, tmp_path, "never heard of it")
