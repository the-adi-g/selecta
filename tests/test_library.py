"""Phase 4: hashing stability, normalization, dedup, and ingest/transcode."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from selecta.config import Settings
from selecta.db import Database
from selecta.hashing import hash_file
from selecta.library import (
    TrackMeta,
    dedup,
    ingest_path,
    normalize_track_key,
    quality_rank,
    reconcile,
    render_relative_path,
)


def _settings(library_root: Path, name_format: str = "{artist} - {title}") -> Settings:
    return Settings.model_validate(
        {"library": {"path": str(library_root), "name_format": name_format}}
    )


# --------------------------------------------------------------------------- #
# Hashing
# --------------------------------------------------------------------------- #


def test_hash_is_stable_and_content_addressed(tmp_path: Path) -> None:
    a = tmp_path / "a.bin"
    b = tmp_path / "b.bin"  # same content, different name/location
    a.write_bytes(b"identical")
    b.write_bytes(b"identical")
    assert hash_file(a) == hash_file(b)

    a.write_bytes(b"different")
    assert hash_file(a) != hash_file(b)


# --------------------------------------------------------------------------- #
# Normalization
# --------------------------------------------------------------------------- #


def test_normalize_is_case_and_punctuation_insensitive() -> None:
    assert normalize_track_key("Bicep", "Glue") == normalize_track_key("bicep", "  glue! ")


def test_normalize_preserves_remix_suffix() -> None:
    original = normalize_track_key("Bicep", "Glue")
    remix = normalize_track_key("Bicep", "Glue (Bicep Remix)")
    assert original != remix  # a remix is NOT a duplicate of the original


def test_quality_rank_prefers_lossless_then_bitrate() -> None:
    assert quality_rank("flac") > quality_rank("mp3", bitrate_kbps=320)
    assert quality_rank("mp3", bitrate_kbps=320) > quality_rank("mp3", bitrate_kbps=128)


# --------------------------------------------------------------------------- #
# Filename rendering
# --------------------------------------------------------------------------- #


def test_render_relative_path_basic() -> None:
    rel = render_relative_path("{artist} - {title}", TrackMeta(artist="Bicep", title="Glue"))
    assert rel == Path("Bicep - Glue")


def test_render_relative_path_allows_template_subdirs() -> None:
    rel = render_relative_path(
        "{artist}/{title}", TrackMeta(artist="Four Tet", title="Baby")
    )
    assert rel == Path("Four Tet/Baby")


def test_render_relative_path_sanitizes_token_separators() -> None:
    # A slash inside the artist value must not create a spurious directory.
    rel = render_relative_path("{artist}", TrackMeta(artist="AC/DC"))
    assert rel == Path("ACDC")


def test_render_relative_path_empty_falls_back() -> None:
    rel = render_relative_path("{artist} - {title}", TrackMeta())
    assert rel == Path("unknown")


# --------------------------------------------------------------------------- #
# Ingest (transcoder + reader injected — no ffmpeg/mutagen in the core suite)
# --------------------------------------------------------------------------- #


def _fake_reader(meta: TrackMeta):
    return lambda _path: meta


def test_ingest_lays_file_out_per_name_format(tmp_path: Path) -> None:
    src = tmp_path / "download" / "raw.flac"
    src.parent.mkdir()
    src.write_bytes(b"AUDIO")
    settings = _settings(tmp_path / "lib")

    result = ingest_path(
        src,
        settings=settings,
        reader=_fake_reader(TrackMeta(artist="Bicep", title="Glue", format="flac")),
    )
    assert result.path == tmp_path / "lib" / "Bicep - Glue.flac"
    assert result.path.exists()
    assert not src.exists()  # moved, not copied
    assert result.content_hash == hash_file(result.path)
    assert result.transcoded is False


def test_ingest_transcodes_wav_with_injected_transcoder(tmp_path: Path) -> None:
    src = tmp_path / "download" / "tune.wav"
    src.parent.mkdir()
    src.write_bytes(b"RIFFWAVE")
    settings = _settings(tmp_path / "lib")

    def fake_transcoder(s: Path, d: Path) -> None:
        d.write_bytes(b"FLACDATA")  # pretend ffmpeg produced a FLAC

    result = ingest_path(
        src,
        settings=settings,
        reader=_fake_reader(TrackMeta(artist="A", title="B", format="flac")),
        transcoder=fake_transcoder,
    )
    assert result.transcoded is True
    assert result.path.suffix == ".flac"
    assert result.path.read_bytes() == b"FLACDATA"
    assert not src.exists()


def test_ingest_preserves_dots_in_name(tmp_path: Path) -> None:
    # Regression: with_suffix() used to truncate "Glue 2.0" -> "Glue 2".
    src = tmp_path / "download" / "raw.flac"
    src.parent.mkdir()
    src.write_bytes(b"AUDIO")
    result = ingest_path(
        src,
        settings=_settings(tmp_path / "lib"),
        reader=_fake_reader(TrackMeta(artist="Bicep", title="Glue 2.0", format="flac")),
    )
    assert result.path == tmp_path / "lib" / "Bicep - Glue 2.0.flac"
    assert result.path.exists()


def test_ingest_disambiguates_colliding_distinct_files(tmp_path: Path) -> None:
    # Two *different* files that render to the same name must not clobber.
    settings = _settings(tmp_path / "lib")
    reader = _fake_reader(TrackMeta(artist="Bicep", title="Glue", format="flac"))

    first = tmp_path / "dl" / "one.flac"
    first.parent.mkdir()
    first.write_bytes(b"FIRST")
    r1 = ingest_path(first, settings=settings, reader=reader)

    second = tmp_path / "dl" / "two.flac"
    second.write_bytes(b"SECOND-DIFFERENT")
    r2 = ingest_path(second, settings=settings, reader=reader)

    assert r1.path != r2.path  # not overwritten
    assert r1.path.read_bytes() == b"FIRST"
    assert r2.path.read_bytes() == b"SECOND-DIFFERENT"


def test_ingest_identical_content_is_idempotent(tmp_path: Path) -> None:
    settings = _settings(tmp_path / "lib")
    reader = _fake_reader(TrackMeta(artist="Bicep", title="Glue", format="flac"))

    first = tmp_path / "dl" / "one.flac"
    first.parent.mkdir()
    first.write_bytes(b"SAME")
    r1 = ingest_path(first, settings=settings, reader=reader)

    second = tmp_path / "dl" / "two.flac"
    second.write_bytes(b"SAME")  # identical content
    r2 = ingest_path(second, settings=settings, reader=reader)

    assert r1.path == r2.path  # collapsed onto the canonical copy
    assert not second.exists()  # duplicate source dropped


def test_read_metadata_reads_isrc_from_flac(tmp_path: Path, make_clip) -> None:
    import mutagen.flac

    from selecta.library import read_metadata

    clip = make_clip("tagged.flac", seconds=0.2)
    # make_clip writes actual FLAC data when the name ends .flac (soundfile
    # picks the container from the suffix), so mutagen can tag it.
    audio = mutagen.flac.FLAC(clip)
    audio["artist"] = "Bicep"
    audio["title"] = "Glue"
    audio["isrc"] = "gb-arl-93-00135"
    audio.save()

    meta = read_metadata(clip)
    assert meta.artist == "Bicep" and meta.title == "Glue"
    assert meta.isrc == "GBARL9300135"  # normalized: upper, dashes stripped


def test_read_metadata_isrc_absent_is_none(tmp_path: Path, make_clip) -> None:
    from selecta.library import read_metadata

    clip = make_clip("plain.flac", seconds=0.2)
    assert read_metadata(clip).isrc is None


# --------------------------------------------------------------------------- #
# Dedup
# --------------------------------------------------------------------------- #


def test_dedup_keeps_present_file_over_missing_lossless(tmp_path: Path) -> None:
    # Regression: a missing-file FLAC row must not out-rank a present MP3 and
    # cause the only playable file to be deleted.
    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    mp3 = _add_file_track(db, lib, "a.mp3", b"mp3", artist="Bicep", title="Glue", fmt="mp3")
    # A flac row whose file never existed / was moved away.
    ghost = db.upsert_track(
        content_hash="ghost", filepath=str(lib / "gone.flac"),
        artist="Bicep", title="Glue", format="flac",
    )
    result = dedup(db)
    assert mp3 in result.kept and ghost in result.removed
    assert (lib / "a.mp3").exists()  # real file survives


def _add_file_track(db: Database, root: Path, name: str, content: bytes, *, artist: str,
                    title: str, fmt: str) -> int:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return db.upsert_track(
        content_hash=hash_file(path),
        filepath=str(path),
        artist=artist,
        title=title,
        format=fmt,
    )


def test_dedup_groups_by_isrc_across_spellings(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    a = _add_file_track(db, lib, "a.flac", b"FLACBYTES!", artist="Bicep", title="Glue", fmt="flac")
    b = _add_file_track(db, lib, "b.mp3", b"tiny", artist="BICEP", title="Glue (Original Mix)",
                        fmt="mp3")
    db.fill_track_meta(a, isrc="GBABC1234567")
    db.fill_track_meta(b, isrc="GBABC1234567")
    result = dedup(db)
    # Different normalized titles, same ISRC -> one group, flac kept.
    assert result.kept == [a]
    assert result.removed == [b]


def test_dedup_migrates_memberships_to_keeper(tmp_path: Path) -> None:
    from selecta.db import EventKind

    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    keeper = _add_file_track(db, lib, "a.flac", b"FLACBYTES!", artist="Bicep", title="Glue",
                             fmt="flac")
    loser = _add_file_track(db, lib, "b.mp3", b"tiny", artist="Bicep", title="Glue", fmt="mp3")
    shared = db.upsert_playlist("spotify://p1", "Warmup")
    only_loser = db.upsert_playlist("manual:Wedding", "Wedding")
    db.add_membership(shared, keeper)
    db.add_membership(shared, loser)
    db.add_membership(only_loser, loser)
    db.fill_track_meta(loser, isrc="GBXYZ7654321")

    result = dedup(db)
    assert result.kept == [keeper] and result.removed == [loser]
    # The keeper inherited the loser's exclusive membership and its ISRC.
    member_ids = {t.id for t in db.tracks_in_playlist(only_loser)}
    assert member_ids == {keeper}
    kept = db.get_track(keeper)
    assert kept is not None and kept.isrc == "GBXYZ7654321"
    kinds = [e.kind for e in db.events_since("1970")]
    assert kinds.count(EventKind.TRACK_REPLACED.value) == 1


def test_reconcile_records_forgotten_event(tmp_path: Path) -> None:
    from selecta.db import EventKind

    db = Database.open(":memory:")
    gone = tmp_path / "gone.flac"
    gone.write_bytes(b"x")
    tid = db.upsert_track(content_hash="h1", filepath=str(gone), title="U", artist="DJ S")
    gone.unlink()
    result = reconcile(db)
    assert result.forgotten == [tid]
    events = [e for e in db.events_since("1970") if e.kind == EventKind.TRACK_FORGOTTEN.value]
    assert len(events) == 1 and events[0].title == "U" and events[0].detail == str(gone)


def test_membership_events_fire_only_on_state_change() -> None:
    from selecta.db import EventKind

    db = Database.open(":memory:")
    tid = db.upsert_track(content_hash="m1", filepath="/a.flac", title="Glue", artist="Bicep")
    pid = db.upsert_playlist("spotify://p1", "Warmup")

    db.add_membership(pid, tid)
    db.add_membership(pid, tid)  # poll re-add: no new event
    db.mark_membership_removed(pid, tid)
    db.mark_membership_removed(pid, tid)  # already removed: no new event
    db.add_membership(pid, tid)  # re-add after removal: new event

    kinds = [e.kind for e in db.events_since("1970")]
    assert kinds.count(EventKind.MEMBERSHIP_ADDED.value) == 2
    assert kinds.count(EventKind.MEMBERSHIP_REMOVED.value) == 1
    added = [e for e in db.events_since("1970")
             if e.kind == EventKind.MEMBERSHIP_ADDED.value]
    assert all(e.detail == "Warmup" for e in added)


def test_reconcile_forgets_missing_files(tmp_path: Path) -> None:
    from selecta.library import reconcile

    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    kept = _add_file_track(db, lib, "a.flac", b"A", artist="X", title="Keep", fmt="flac")
    ghost = _add_file_track(db, lib, "b.flac", b"B", artist="X", title="Gone", fmt="flac")
    pid = db.upsert_playlist("https://open.spotify.com/playlist/p", "P")
    db.add_membership(pid, ghost)
    db.record_analysis(ghost, analyzer_version="1", bpm=120)
    (lib / "b.flac").unlink()

    result = reconcile(db)

    assert result.forgotten == [ghost]
    assert [t.id for t in db.all_tracks()] == [kept]
    # cascades: membership and analysis rows are gone too
    assert db.tracks_in_playlist(pid) == []
    assert db.get_analysis(ghost) is None


def test_reconcile_noop_when_all_files_present(tmp_path: Path) -> None:
    from selecta.library import reconcile

    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    _add_file_track(db, lib, "a.flac", b"A", artist="X", title="Keep", fmt="flac")
    assert reconcile(db).forgotten == []


def test_dedup_keeps_flac_over_mp3(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    mp3 = _add_file_track(db, lib, "a.mp3", b"mp3", artist="Bicep", title="Glue", fmt="mp3")
    flac = _add_file_track(db, lib, "a.flac", b"flacdata", artist="Bicep", title="Glue", fmt="flac")

    result = dedup(db)
    assert flac in result.kept
    assert mp3 in result.removed
    assert db.get_track(mp3) is None  # row removed
    assert not (lib / "a.mp3").exists()  # file removed
    assert (lib / "a.flac").exists()  # keeper untouched


def test_dedup_leaves_distinct_tracks_alone(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    a = _add_file_track(db, lib, "a.flac", b"a", artist="Bicep", title="Glue", fmt="flac")
    b = _add_file_track(db, lib, "b.flac", b"b", artist="Bicep", title="Apricots", fmt="flac")
    result = dedup(db)
    assert set(result.kept) == {a, b}
    assert result.removed == []


def test_dedup_remix_not_collapsed(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    lib = tmp_path / "lib"
    orig = _add_file_track(db, lib, "o.flac", b"o", artist="Bicep", title="Glue", fmt="flac")
    remix = _add_file_track(
        db, lib, "r.flac", b"r", artist="Bicep", title="Glue (Disclosure Remix)", fmt="flac"
    )
    result = dedup(db)
    assert set(result.kept) == {orig, remix}


# --------------------------------------------------------------------------- #
# Real ffmpeg transcode (heavy native dep — opt-in via -m native)
# --------------------------------------------------------------------------- #


@pytest.mark.native
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_real_ffmpeg_transcode_produces_flac(tmp_path: Path) -> None:
    import numpy as np
    import soundfile as sf

    from selecta.library import ffmpeg_transcode_to_flac

    # Synthetic clip: 1s of a 220 Hz tone. NEVER real/copyrighted audio.
    sr = 22050
    t = np.linspace(0, 1.0, sr, endpoint=False)
    samples = (0.2 * np.sin(2 * np.pi * 220 * t)).astype("float32")
    wav = tmp_path / "tone.wav"
    sf.write(wav, samples, sr)

    flac = tmp_path / "tone.flac"
    ffmpeg_transcode_to_flac(wav, flac)
    assert flac.exists() and flac.stat().st_size > 0
    # The FLAC must be readable and carry the audio.
    data, rate = sf.read(flac)
    assert rate == sr and len(data) == sr


# --------------------------------------------------------------------------- #
# Ingest hashes each file once
# --------------------------------------------------------------------------- #


def _counting_hash(counter: dict[str, int]):
    """Wrap hash_file so tests can assert on how many whole-file reads happen."""
    import selecta.library as library_module

    real = library_module.hash_file

    def counted(path):
        counter["reads"] = counter.get("reads", 0) + 1
        return real(path)

    return counted


def test_ingest_reuses_a_known_hash_instead_of_rereading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "in" / "Bicep - Glue.flac"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"audio-bytes")
    settings = _settings(tmp_path)

    counter: dict[str, int] = {}
    monkeypatch.setattr("selecta.library.hash_file", _counting_hash(counter))

    known = hash_file(src)
    ingested = ingest_path(src, settings=settings, reader=lambda _p: TrackMeta(
        artist="Bicep", title="Glue"), known_hash=known)

    assert ingested.content_hash == known
    assert ingested.path.read_bytes() == b"audio-bytes"
    assert counter.get("reads", 0) == 0, "a move preserves content; no rehash needed"


def test_ingest_without_a_known_hash_still_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "in" / "Bicep - Glue.flac"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"audio-bytes")

    counter: dict[str, int] = {}
    monkeypatch.setattr("selecta.library.hash_file", _counting_hash(counter))
    ingested = ingest_path(
        src, settings=_settings(tmp_path), reader=lambda _p: TrackMeta(artist="A", title="B")
    )
    assert ingested.content_hash == hash_file(ingested.path)
    assert counter.get("reads", 0) == 1


def test_ingest_differing_sizes_short_circuit_without_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two distinct rips rendering to the same name must not both be read."""
    settings = _settings(tmp_path)
    reader = lambda _p: TrackMeta(artist="Bicep", title="Glue")  # noqa: E731

    first = tmp_path / "in" / "a.flac"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"short")
    ingest_path(first, settings=settings, reader=reader)

    second = tmp_path / "in" / "b.flac"
    second.write_bytes(b"a much longer set of bytes")

    counter: dict[str, int] = {}
    monkeypatch.setattr("selecta.library.hash_file", _counting_hash(counter))
    result = ingest_path(second, settings=settings, reader=reader, known_hash=hash_file(second))

    # Sizes differ, so neither file is read to know they are not the same track.
    assert counter.get("reads", 0) == 0
    assert result.path.name == "Bicep - Glue (2).flac"


def test_reingesting_identical_content_drops_the_duplicate(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    reader = lambda _p: TrackMeta(artist="Bicep", title="Glue")  # noqa: E731

    first = tmp_path / "in" / "a.flac"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"identical")
    canonical = ingest_path(first, settings=settings, reader=reader)

    second = tmp_path / "in" / "b.flac"
    second.write_bytes(b"identical")
    again = ingest_path(second, settings=settings, reader=reader, known_hash=hash_file(second))

    assert again.path == canonical.path
    assert again.content_hash == canonical.content_hash
    assert not second.exists(), "the duplicate source is removed"
