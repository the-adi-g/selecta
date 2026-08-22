"""Phase 6: controlled vocab, value mapping, and format-aware round trips.

FLAC round trips run in the core suite (soundfile writes a real FLAC container,
no ffmpeg needed). mp3/m4a need ffmpeg to manufacture a container, so they are
marked ``native``.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from selecta.config import Settings
from selecta.db import Database, TrackStatus
from selecta.tag import (
    DEFAULT_GENRE_VOCAB,
    NO_PLAYLIST_COMMENT,
    TagError,
    TagValues,
    map_vocab,
    tag_tracks,
    write_tags,
)

# --------------------------------------------------------------------------- #
# Controlled vocabulary + value composition
# --------------------------------------------------------------------------- #


def test_map_vocab_maps_known_and_passes_unknown() -> None:
    assert map_vocab("Deep House", DEFAULT_GENRE_VOCAB) == "House"
    assert map_vocab("Witch House", DEFAULT_GENRE_VOCAB) == "Witch House"  # unknown -> passthrough
    assert map_vocab(None, DEFAULT_GENRE_VOCAB) is None


def test_tagvalues_key_field_prefers_camelot() -> None:
    assert TagValues(key="Am", camelot="8A").key_field == "8A"
    assert TagValues(key="Am").key_field == "Am"


def test_tagvalues_comment_is_lean() -> None:
    # Key/Camelot live in the key field — the comment carries only what has
    # no other home (where the track came from).
    assert "8A" not in TagValues(key="Am", camelot="8A").comment


def test_comment_marks_tracks_that_came_from_no_playlist() -> None:
    """An empty Comment is invisible to a rekordbox Intelligent Playlist, so
    'no playlist' has to be said out loud rather than left blank."""
    assert TagValues().comment == NO_PLAYLIST_COMMENT
    assert TagValues(key="Am", camelot="8A").comment == NO_PLAYLIST_COMMENT
    # Every track ends up filterable on Comments, one way or the other.
    assert TagValues(playlists=("Inbox",)).comment != NO_PLAYLIST_COMMENT


# --------------------------------------------------------------------------- #
# FLAC round trip (core suite)
# --------------------------------------------------------------------------- #


@pytest.fixture
def flac_file(tmp_path: Path) -> Path:
    sr = 22050
    t = np.linspace(0, 1.0, sr, endpoint=False)
    samples = (0.2 * np.sin(2 * np.pi * 220 * t)).astype("float32")
    path = tmp_path / "track.flac"
    sf.write(path, samples, sr)
    return path


def test_comment_includes_playlists_for_smart_lists() -> None:
    values = TagValues(key="Am", camelot="8A", playlists=("Inbox", "Peak Hour"))
    assert values.comment == "From Inbox, Peak Hour"


def test_tag_tracks_refresh_rewrites_tagged(flac_file: Path) -> None:
    db = Database.open(":memory:")
    settings = Settings.model_validate({"library": {"path": str(flac_file.parent)}})
    tid = db.upsert_track(content_hash="h", filepath=str(flac_file))
    db.set_status(tid, TrackStatus.ANALYZED)
    db.record_analysis(tid, analyzer_version="1", bpm=128)
    assert tag_tracks(db, settings).tagged == 1
    assert tag_tracks(db, settings).tagged == 0  # normal run skips tagged
    assert tag_tracks(db, settings, refresh=True).tagged == 1  # refresh re-writes


def test_source_names_are_stripped(flac_file: Path) -> None:
    db = Database.open(":memory:")
    settings = Settings.model_validate({"library": {"path": str(flac_file.parent)}})
    tid = db.upsert_track(content_hash="h", filepath=str(flac_file))
    pid = db.upsert_playlist("https://open.spotify.com/playlist/p", "Bamboo set skeleton ")
    db.add_membership(pid, tid)
    db.set_status(tid, TrackStatus.ANALYZED)
    db.record_analysis(tid, analyzer_version="1", bpm=128)
    tag_tracks(db, settings)
    import mutagen

    audio = mutagen.File(flac_file)
    assert audio["COMMENT"] == ["From Bamboo set skeleton"]  # no trailing space


def test_flac_round_trip(flac_file: Path) -> None:
    import mutagen

    values = TagValues(bpm=128.4, key="Am", camelot="8A", genre="House",
                       playlists=("Inbox",))
    write_tags(flac_file, values)

    audio = mutagen.File(flac_file)
    assert audio["BPM"] == ["128"]  # rounded
    assert audio["INITIALKEY"] == ["8A"]  # camelot in key field
    assert audio["GENRE"] == ["House"]
    assert audio["COMMENT"] == ["From Inbox"]


def test_writing_clears_fields_selecta_retired(flac_file: Path) -> None:
    """A library tagged before energy/mood were dropped still carries their
    values; writing has to remove them or nothing ever will."""
    import mutagen

    stale = mutagen.File(flac_file)
    stale["GROUPING"] = "Deep"
    stale["RATING"] = "60"
    stale.save()

    write_tags(flac_file, TagValues(bpm=128.4, genre="House"))

    audio = mutagen.File(flac_file)
    assert "GROUPING" not in audio
    assert "RATING" not in audio
    assert audio["GENRE"] == ["House"]  # the fields we do own still land


def test_flac_tagging_is_idempotent(flac_file: Path) -> None:
    import mutagen

    values = TagValues(bpm=120, camelot="5A", genre="Techno")
    write_tags(flac_file, values)
    write_tags(flac_file, values)  # second write must not duplicate fields
    audio = mutagen.File(flac_file)
    assert audio["BPM"] == ["120"]
    assert len(audio["GENRE"]) == 1


def test_flac_tagging_preserves_unrelated_tags(flac_file: Path) -> None:
    import mutagen

    audio = mutagen.File(flac_file)
    audio["ARTIST"] = "Bicep"
    audio.save()

    write_tags(flac_file, TagValues(bpm=124, genre="House"))
    audio = mutagen.File(flac_file)
    assert audio["ARTIST"] == ["Bicep"]  # untouched
    assert audio["BPM"] == ["124"]


def test_wav_is_rejected(tmp_path: Path) -> None:
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"RIFF")
    with pytest.raises(TagError, match="WAV"):
        write_tags(wav, TagValues(bpm=120))


def test_unknown_format_rejected(tmp_path: Path) -> None:
    other = tmp_path / "x.aac"
    other.write_bytes(b"x")
    with pytest.raises(TagError):
        write_tags(other, TagValues(bpm=120))


# --------------------------------------------------------------------------- #
# Orchestration over the DB
# --------------------------------------------------------------------------- #


def test_tag_tracks_advances_status_and_groups_source(flac_file: Path) -> None:
    import mutagen

    db = Database.open(":memory:")
    settings = Settings.model_validate({"library": {"path": str(flac_file.parent)}})
    tid = db.upsert_track(content_hash="h", filepath=str(flac_file), artist="Bicep", title="Glue")
    db.set_status(tid, TrackStatus.ANALYZED)
    db.record_analysis(tid, analyzer_version="1", bpm=128, camelot="8A",
                       genre="deep house")
    pid = db.upsert_playlist("spotify://p", "Inbox")
    db.add_membership(pid, tid)

    summary = tag_tracks(db, settings)
    assert summary.tagged == 1 and summary.failed == 0
    assert db.get_track(tid).status == TrackStatus.TAGGED.value  # type: ignore[union-attr]

    audio = mutagen.File(flac_file)
    assert audio["GENRE"] == ["House"]  # mapped via vocab
    assert audio["COMMENT"] == ["From Inbox"]  # playlists (filterable field)


# --------------------------------------------------------------------------- #
# mp3 / m4a round trips (need ffmpeg to build a container -> native)
# --------------------------------------------------------------------------- #


def _encode(make_clip: Callable[..., Path], out_name: str, codec: str, ext: str) -> Path:
    src = make_clip("src.wav")
    out = src.parent / f"{out_name}{ext}"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c:a", codec, str(out)],
        check=True,
    )
    return out


@pytest.mark.native
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_mp3_round_trip(make_clip: Callable[..., Path]) -> None:
    import mutagen

    mp3 = _encode(make_clip, "track", "libmp3lame", ".mp3")
    write_tags(mp3, TagValues(bpm=130, key="Am", camelot="8A", genre="Techno",
                              playlists=("Inbox",)))
    audio = mutagen.File(mp3)
    assert audio["TBPM"].text == ["130"]
    assert audio["TKEY"].text == ["8A"]
    assert audio["TCON"].text == ["Techno"]
    assert audio["COMM::eng"].text == ["From Inbox"]


@pytest.mark.native
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_m4a_round_trip(make_clip: Callable[..., Path]) -> None:
    from mutagen.mp4 import MP4

    m4a = _encode(make_clip, "track", "aac", ".m4a")
    write_tags(m4a, TagValues(bpm=126, camelot="9A", genre="House"))
    audio = MP4(m4a)
    assert audio["tmpo"] == [126]
    assert audio["\xa9gen"] == ["House"]
    assert bytes(audio["----:com.apple.iTunes:initialkey"][0]).decode() == "9A"


def test_tagging_refreshes_content_hash(tmp_path: Path) -> None:
    """Tag writes change file bytes; the stored hash must follow (or every
    tagged file looks new to hash dedup and import forever)."""
    import numpy as np
    import soundfile as sf

    from selecta.config import Settings
    from selecta.db import Database, TrackStatus
    from selecta.hashing import hash_file
    from selecta.tag import tag_tracks

    clip = tmp_path / "a.flac"
    t = np.linspace(0, 0.3, 6615, endpoint=False)
    sf.write(clip, (0.2 * np.sin(2 * np.pi * 220 * t)).astype("float32"), 22050)

    db = Database.open(":memory:")
    original_hash = hash_file(clip)
    tid = db.upsert_track(
        content_hash=original_hash, filepath=str(clip), artist="Bicep", title="Glue",
        format="flac", status=TrackStatus.ANALYZED,
    )
    db.record_analysis(tid, analyzer_version="2", bpm=124.0, key="Am", camelot="8A",
                       genre="House")

    settings = Settings.model_validate({"library": {"path": str(tmp_path)}})
    summary = tag_tracks(db, settings)
    assert summary.tagged == 1

    track = db.get_track(tid)
    assert track is not None
    on_disk = hash_file(clip)
    assert track.content_hash == on_disk  # refreshed
    assert on_disk != original_hash  # tags really did change the bytes



def test_clear_retired_is_absent_tolerant() -> None:
    """Called on files that never had the fields, so a missing key is normal."""
    from selecta.tag import _clear_retired

    store: dict[str, str] = {"GROUPING": "Deep", "RATING": "60"}
    _clear_retired(store.pop, ("GROUPING", "RATING"))
    assert store == {}
    _clear_retired(store.pop, ("GROUPING", "RATING"))  # second pass must not raise
