"""Manual imports: collection, move semantics, dedup safety, inbox sweep."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from selecta.cli import app
from selecta.config import Settings
from selecta.db import Database, SourceChannel, TrackStatus
from selecta.hashing import hash_file
from selecta.importer import (
    collect_audio_files,
    import_paths,
    prune_empty_dirs,
    scan_library,
    sweep_inbox,
)
from selecta.library import TrackMeta

runner = CliRunner()


def _settings(tmp_path: Path, *, inbox: Path | None = None) -> Settings:
    payload: dict = {"library": {"path": str(tmp_path / "lib")}}
    if inbox is not None:
        payload["library"]["inbox_path"] = str(inbox)
    return Settings.model_validate(payload)


def _reader(meta: TrackMeta):
    return lambda _path: meta


META = TrackMeta(artist="Bicep", title="Glue", format="flac")


def test_collect_skips_partials_dotfiles_and_non_audio(tmp_path: Path) -> None:
    (tmp_path / "a.flac").write_bytes(b"A")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.mp3").write_bytes(b"B")
    (tmp_path / ".hidden.flac").write_bytes(b"H")
    (tmp_path / "c.flac.part").write_bytes(b"P")
    (tmp_path / "notes.txt").write_bytes(b"T")
    files = collect_audio_files([tmp_path])
    assert [f.name for f in files] == ["a.flac", "b.mp3"]


def test_collect_skips_empty_files(tmp_path: Path) -> None:
    # A truncated transfer leaves a 0-byte husk no decoder can open; letting it
    # in buys a row that fails analysis on every run forever.
    (tmp_path / "good.flac").write_bytes(b"AUDIO")
    (tmp_path / "truncated.flac").write_bytes(b"")
    assert [f.name for f in collect_audio_files([tmp_path])] == ["good.flac"]


def test_import_moves_file_into_library_with_channel(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    src = tmp_path / "downloads" / "raw.flac"
    src.parent.mkdir()
    src.write_bytes(b"AUDIO-CONTENT")

    summary = import_paths(db, settings, [src], reader=_reader(META))
    assert summary.imported == 1 and summary.failed == 0
    assert not src.exists()  # moved, not copied
    track = db.get_track(summary.track_ids[0])
    assert track is not None
    assert Path(track.filepath) == tmp_path / "lib" / "Bicep - Glue.flac"
    assert Path(track.filepath).exists()
    assert track.channel == SourceChannel.IMPORT.value
    assert track.status == TrackStatus.DOWNLOADED.value


def test_reimport_same_content_is_duplicate_and_source_removed(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    src = tmp_path / "one.flac"
    src.write_bytes(b"SAME")
    import_paths(db, settings, [src], reader=_reader(META))

    again = tmp_path / "two.flac"
    again.write_bytes(b"SAME")
    summary = import_paths(db, settings, [again], reader=_reader(META))
    assert summary.imported == 0 and summary.duplicates == 1
    assert not again.exists()  # stray copy dropped
    assert db.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1


def test_import_of_canonical_file_leaves_it_in_place(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    src = tmp_path / "one.flac"
    src.write_bytes(b"CANON")
    import_paths(db, settings, [src], reader=_reader(META))
    canonical = tmp_path / "lib" / "Bicep - Glue.flac"
    assert canonical.exists()

    summary = import_paths(db, settings, [canonical], reader=_reader(META))
    assert summary.duplicates == 1
    assert canonical.exists()  # never unlinked
    track = db.get_track_by_hash(hash_file(canonical))
    assert track is not None and Path(track.filepath) == canonical


def test_import_playlist_membership_records_manual_source(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    src = tmp_path / "one.flac"
    src.write_bytes(b"AUDIO")
    summary = import_paths(db, settings, [src], playlist_name="Wedding", reader=_reader(META))

    row = db.conn.execute("SELECT source, name FROM playlists").fetchone()
    assert row["source"] == "manual:Wedding" and row["name"] == "Wedding"
    pid = db.upsert_playlist("manual:Wedding")
    assert {t.id for t in db.tracks_in_playlist(pid)} == set(summary.track_ids)

    # A duplicate import still records membership.
    again = tmp_path / "two.flac"
    again.write_bytes(b"AUDIO")
    dup = import_paths(db, settings, [again], playlist_name="Wedding", reader=_reader(META))
    assert dup.duplicates == 1
    assert {t.id for t in db.tracks_in_playlist(pid)} == set(summary.track_ids)


def test_sweep_inbox_unconfigured_returns_none(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    assert sweep_inbox(db, _settings(tmp_path)) is None


def test_sweep_inbox_age_gate(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    settings = _settings(tmp_path, inbox=inbox)
    fresh = inbox / "fresh.flac"
    fresh.write_bytes(b"FRESH")
    mtime = fresh.stat().st_mtime

    # Clock says the file was modified "just now" -> skipped.
    early = sweep_inbox(db, settings, now=lambda: mtime + 1, reader=_reader(META))
    assert early is not None and early.imported == 0
    assert fresh.exists()

    # Clock past the gate -> imported and moved out of the inbox.
    late = sweep_inbox(db, settings, now=lambda: mtime + 3600, reader=_reader(META))
    assert late is not None and late.imported == 1
    assert not fresh.exists()


def test_import_cli_end_to_end(tmp_path: Path) -> None:
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    (config / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n"
        "analysis:\n  bpm: false\n  key: false\n  genre: false\n  mood: false\n"
        "  energy: false\n",
        encoding="utf-8",
    )
    flags = ["--config", str(config), "--data", str(data)]

    import numpy as np
    import soundfile as sf

    src = tmp_path / "own.flac"
    t = np.linspace(0, 0.5, 11025, endpoint=False)
    sf.write(src, (0.2 * np.sin(2 * np.pi * 220 * t)).astype("float32"), 22050)

    result = runner.invoke(app, [*flags, "import", str(src), "--playlist", "Crate"])
    assert result.exit_code == 0, result.output
    assert "Imported 1 track(s)" in result.output
    assert "Attached to playlist 'Crate'" in result.output
    assert not src.exists()


def test_import_cli_missing_path_exits_2(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    flags = ["--config", str(config), "--data", str(tmp_path / "data")]
    result = runner.invoke(app, [*flags, "import", str(tmp_path / "nope.flac")])
    assert result.exit_code == 2
    assert "Not found" in result.output


# --------------------------------------------------------------------------- #
# prune
# --------------------------------------------------------------------------- #


def _prune_env(tmp_path: Path) -> tuple[Path, list[str]]:
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    (config / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    return data, ["--config", str(config), "--data", str(data)]


def test_prune_deletes_only_fully_removed_spotify_tracks(tmp_path: Path) -> None:
    data, flags = _prune_env(tmp_path)
    lib = tmp_path / "lib"
    lib.mkdir()
    db = Database.open(data / "pipeline.db")

    def _track(name: str, content: bytes) -> int:
        path = lib / name
        path.write_bytes(content)
        return db.upsert_track(content_hash=hash_file(path), filepath=str(path),
                               artist="A", title=name)

    spotify_pid = db.upsert_playlist("https://open.spotify.com/playlist/p1", "Inbox")
    txt_pid = db.upsert_playlist(str(tmp_path / "l.txt"), "l")
    manual_pid = db.upsert_playlist("manual:Wedding", "Wedding")

    # 1: removed from spotify, no other membership -> pruned.
    gone = _track("gone.flac", b"GONE")
    db.add_membership(spotify_pid, gone)
    db.mark_membership_removed(spotify_pid, gone)
    # 2: removed from spotify but still in a manual playlist -> kept.
    kept_active = _track("kept-active.flac", b"ACTIVE")
    db.add_membership(spotify_pid, kept_active)
    db.add_membership(manual_pid, kept_active)
    db.mark_membership_removed(spotify_pid, kept_active)
    # 3: removed from a txt list only -> not a spotify removal, kept.
    kept_txt = _track("kept-txt.flac", b"TXT")
    db.add_membership(txt_pid, kept_txt)
    db.mark_membership_removed(txt_pid, kept_txt)
    # 4: manual import removed from spotify -> channel guard keeps it.
    kept_import = lib / "kept-import.flac"
    kept_import.write_bytes(b"IMP")
    imp = db.upsert_track(content_hash=hash_file(kept_import), filepath=str(kept_import),
                          artist="A", title="imp", channel=SourceChannel.IMPORT)
    db.add_membership(spotify_pid, imp)
    db.mark_membership_removed(spotify_pid, imp)
    db.close()

    result = runner.invoke(app, [*flags, "prune", "--yes"])
    assert result.exit_code == 0, result.output
    assert "1 track(s)" in result.output and "Pruned" in result.output
    assert not (lib / "gone.flac").exists()
    assert (lib / "kept-active.flac").exists()
    assert (lib / "kept-txt.flac").exists()
    assert kept_import.exists()

    check = Database.open(data / "pipeline.db")
    assert check.get_track(gone) is None  # forgotten
    assert check.get_track(kept_active) is not None


def test_prune_nothing_to_do(tmp_path: Path) -> None:
    _data, flags = _prune_env(tmp_path)
    result = runner.invoke(app, [*flags, "prune", "--yes"])
    assert result.exit_code == 0
    assert "Nothing to prune" in result.output


def test_prune_aborts_without_confirmation(tmp_path: Path) -> None:
    data, flags = _prune_env(tmp_path)
    lib = tmp_path / "lib"
    lib.mkdir()
    db = Database.open(data / "pipeline.db")
    path = lib / "gone.flac"
    path.write_bytes(b"GONE")
    tid = db.upsert_track(content_hash=hash_file(path), filepath=str(path),
                          artist="A", title="gone")
    pid = db.upsert_playlist("https://open.spotify.com/playlist/p1", "Inbox")
    db.add_membership(pid, tid)
    db.mark_membership_removed(pid, tid)
    db.close()

    result = runner.invoke(app, [*flags, "prune"], input="n\n")
    assert result.exit_code == 1
    assert path.exists()  # nothing deleted


def test_import_adopts_copy_when_the_canonical_file_is_gone(tmp_path: Path) -> None:
    # A row whose file vanished must never cause the surviving copy to be
    # deleted — that would destroy the last bytes we have.
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    src = tmp_path / "one.flac"
    src.write_bytes(b"ONLY-COPY")
    import_paths(db, settings, [src], reader=_reader(META))
    canonical = tmp_path / "lib" / "Bicep - Glue.flac"
    canonical.unlink()  # file lost behind selecta's back; row still points at it

    survivor = tmp_path / "elsewhere" / "backup.flac"
    survivor.parent.mkdir()
    survivor.write_bytes(b"ONLY-COPY")
    summary = import_paths(db, settings, [survivor], reader=_reader(META))

    assert summary.imported == 1 and summary.duplicates == 0
    assert db.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
    track = db.get_track(summary.track_ids[0])
    assert track is not None
    # Re-ingested back to its canonical name rather than deleted.
    assert Path(track.filepath) == canonical
    assert canonical.exists()


def test_scan_library_adopts_untracked_and_flattens(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    stray = tmp_path / "lib" / "Old Playlist" / "01 - untitled.flac"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"STRAY")

    summary = scan_library(db, settings, reader=_reader(META))

    assert summary is not None and summary.imported == 1
    assert (tmp_path / "lib" / "Bicep - Glue.flac").exists()
    assert not stray.exists()
    assert not stray.parent.exists()  # emptied subfolder cleaned up


def test_scan_library_is_idempotent(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "x.flac").write_bytes(b"X")
    first = scan_library(db, settings, reader=_reader(META))
    second = scan_library(db, settings, reader=_reader(META))

    assert first is not None and first.imported == 1
    assert second is not None and second.imported == 0 and second.failed == 0
    assert db.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1


def test_scan_library_missing_root_returns_none(tmp_path: Path) -> None:
    assert scan_library(Database.open(":memory:"), _settings(tmp_path)) is None


def test_prune_empty_dirs_keeps_root_and_occupied(tmp_path: Path) -> None:
    (tmp_path / "empty" / "nested").mkdir(parents=True)
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "keep.flac").write_bytes(b"K")

    prune_empty_dirs(tmp_path)

    assert tmp_path.is_dir()  # never removes the root itself
    assert not (tmp_path / "empty").exists()  # collapses the whole nest
    assert (tmp_path / "full" / "keep.flac").exists()


def test_prune_empty_dirs_disregards_finder_residue(tmp_path: Path) -> None:
    # Finder drops a .DS_Store into every folder it renders; honouring it would
    # strand every flattened playlist folder forever.
    (tmp_path / "stale").mkdir()
    (tmp_path / "stale" / ".DS_Store").write_bytes(b"junk")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / ".DS_Store").write_bytes(b"junk")
    (tmp_path / "notes" / "setlist.txt").write_bytes(b"real")

    prune_empty_dirs(tmp_path)

    assert not (tmp_path / "stale").exists()
    assert (tmp_path / "notes" / "setlist.txt").exists()  # real content protected
