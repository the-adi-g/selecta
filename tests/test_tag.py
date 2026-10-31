"""Spotify metadata written into the file, readable back by any tag reader."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import mutagen
import pytest

from selecta.tag import TagError, TagValues, read_spotify_id, write_tags

VALUES = TagValues(
    artist="Bicep, Hammer", title="Glue", album="Bicep", isrc="GB1", spotify_id="sp1"
)


def test_flac_tags(make_clip: Callable[..., Path]) -> None:
    path = make_clip("a.flac")
    write_tags(path, VALUES)
    audio = mutagen.File(path)
    assert audio["ARTIST"] == ["Bicep, Hammer"] and audio["TITLE"] == ["Glue"]
    assert audio["ALBUM"] == ["Bicep"] and audio["ISRC"] == ["GB1"]
    assert read_spotify_id(path) == "sp1"


def test_flac_tags_replace_what_the_peer_wrote(make_clip: Callable[..., Path]) -> None:
    path = make_clip("a.flac")
    write_tags(path, TagValues(artist="wrong", title="01 - glue_final_v2"))
    write_tags(path, VALUES)
    assert mutagen.File(path)["TITLE"] == ["Glue"]


def test_mp3_tags(tmp_path: Path) -> None:
    path = tmp_path / "a.mp3"
    path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 400)  # a bare MPEG frame header
    write_tags(path, VALUES)
    from mutagen.id3 import ID3

    tags = ID3(path)
    assert str(tags["TPE1"]) == "Bicep, Hammer" and str(tags["TIT2"]) == "Glue"
    assert str(tags["TSRC"]) == "GB1"
    assert read_spotify_id(path) == "sp1"


def test_optional_fields_are_skipped(make_clip: Callable[..., Path]) -> None:
    path = make_clip("a.flac")
    write_tags(path, TagValues(artist="A", title="T"))
    audio = mutagen.File(path)
    assert "ALBUM" not in audio and read_spotify_id(path) is None


def test_an_untaggable_format_is_refused(make_clip: Callable[..., Path]) -> None:
    with pytest.raises(TagError):
        write_tags(make_clip("a.wav"), VALUES)


def test_read_spotify_id_of_garbage_is_none(tmp_path: Path) -> None:
    path = tmp_path / "x.flac"
    path.write_bytes(b"not audio")
    assert read_spotify_id(path) is None
