"""Phase 3: sldl provisioning, invocation rendering, index parsing, and sync.

Everything that would touch the network (binary download, sldl execution) is
mocked. No real Soulseek, no real downloads.
"""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from selecta.config import Secrets, Settings, WatchlistEntry
from selecta.db import Database, TrackStatus
from selecta.hashing import hash_bytes
from selecta.sync import (
    IndexEntry,
    SldlError,
    _record_index,
    detect_platform,
    ensure_sldl,
    index_filename,
    parse_index,
    render_invocation,
    run_sync,
    sldl_asset_name,
    sldl_asset_url,
)


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_validate({"library": {"path": str(tmp_path / "lib")}})


# --------------------------------------------------------------------------- #
# Platform + asset URL
# --------------------------------------------------------------------------- #


def test_detect_platform_linux_x64() -> None:
    plat = detect_platform(system="Linux", machine="x86_64")
    assert plat.key == "linux-x64"
    assert plat.binary_name == "sockseek"
    assert plat.archive_ext == ".tar.gz"
    assert sldl_asset_name(plat, "v3.0.5") == "sockseek_3.0.5_linux-x64.tar.gz"


def test_detect_platform_macos_arm() -> None:
    plat = detect_platform(system="Darwin", machine="arm64")
    assert plat.key == "osx-arm64"


def test_detect_platform_windows_exe() -> None:
    plat = detect_platform(system="Windows", machine="AMD64")
    assert plat.binary_name == "sockseek.exe"
    assert plat.archive_ext == ".zip"


def test_detect_platform_unsupported() -> None:
    with pytest.raises(SldlError):
        detect_platform(system="Plan9", machine="pdp11")


def test_detect_platform_32bit_windows_unsupported() -> None:
    # v3 dropped the 32-bit Windows build; i686 has no arch alias at all.
    with pytest.raises(SldlError):
        detect_platform(system="Windows", machine="i686")


def test_asset_url_is_pinned_release() -> None:
    plat = detect_platform(system="Linux", machine="x86_64")
    url = sldl_asset_url(plat, release="v9.9.9")
    assert url.endswith("/v9.9.9/sockseek_9.9.9_linux-x64.tar.gz")
    assert url.startswith("https://github.com/")


# --------------------------------------------------------------------------- #
# Binary provisioning (download mocked)
# --------------------------------------------------------------------------- #


def _fake_zip(binary_name: str = "sockseek.exe", payload: bytes = b"#!/bin/true\n") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(binary_name, payload)
    return buf.getvalue()


def _fake_targz(binary_name: str = "sockseek", payload: bytes = b"#!/bin/true\n") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo(name=f"release/{binary_name}")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def test_ensure_sldl_downloads_and_extracts(tmp_path: Path) -> None:
    blob = _fake_targz()
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return blob

    plat = detect_platform(system="Linux", machine="x86_64")
    binary = ensure_sldl(tmp_path / "bin", target_platform=plat, fetch=fetch)
    assert binary.exists()
    assert binary.name == "sockseek-v3.0.5"  # version-scoped install
    assert binary.read_bytes() == b"#!/bin/true\n"
    assert binary.stat().st_mode & 0o111  # executable
    assert len(calls) == 1


def test_ensure_sldl_extracts_from_zip_for_windows(tmp_path: Path) -> None:
    blob = _fake_zip()
    plat = detect_platform(system="Windows", machine="AMD64")
    binary = ensure_sldl(tmp_path / "bin", target_platform=plat, fetch=lambda _url: blob)
    assert binary.name == "sockseek-v3.0.5.exe"
    assert binary.read_bytes() == b"#!/bin/true\n"


def test_ensure_sldl_replaces_stale_binaries(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sldl").write_bytes(b"OLD-V2")  # pre-rename binary must not be reused
    (bin_dir / "sockseek-v3.0.0").write_bytes(b"OLD-PIN")
    plat = detect_platform(system="Linux", machine="x86_64")
    binary = ensure_sldl(bin_dir, target_platform=plat, fetch=lambda _url: _fake_targz())
    assert binary.name == "sockseek-v3.0.5"
    assert not (bin_dir / "sldl").exists()
    assert not (bin_dir / "sockseek-v3.0.0").exists()


def test_ensure_sldl_is_idempotent(tmp_path: Path) -> None:
    blob = _fake_targz()
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return blob

    plat = detect_platform(system="Linux", machine="x86_64")
    ensure_sldl(tmp_path / "bin", target_platform=plat, fetch=fetch)
    ensure_sldl(tmp_path / "bin", target_platform=plat, fetch=fetch)  # already present
    assert len(calls) == 1  # no second download


def test_ensure_sldl_checksum_mismatch_raises(tmp_path: Path) -> None:
    blob = _fake_targz()
    plat = detect_platform(system="Linux", machine="x86_64")
    with pytest.raises(SldlError, match="checksum"):
        ensure_sldl(
            tmp_path / "bin",
            target_platform=plat,
            fetch=lambda _url: blob,
            expected_sha256="0" * 64,
        )


def test_ensure_sldl_checksum_match_ok(tmp_path: Path) -> None:
    blob = _fake_targz()
    plat = detect_platform(system="Linux", machine="x86_64")
    binary = ensure_sldl(
        tmp_path / "bin",
        target_platform=plat,
        fetch=lambda _url: blob,
        expected_sha256=hash_bytes(blob),
    )
    assert binary.exists()


# --------------------------------------------------------------------------- #
# Invocation rendering
# --------------------------------------------------------------------------- #


def test_render_invocation_includes_source_and_format(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    entry = WatchlistEntry(source="spotify://playlist/x")
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=entry,
        settings=settings,
        secrets=Secrets(),
        output_dir=tmp_path / "out",
        index_path=tmp_path / "i.csv",
    )
    assert inv.argv[1] == "spotify://playlist/x"  # input is positional in v3
    assert "--input" not in inv.argv
    assert "--output-dir" in inv.argv
    assert "--pref-format" in inv.argv
    assert "flac" in inv.argv


def test_record_index_rejects_empty_downloads(tmp_path: Path) -> None:
    """sockseek can report Done having written nothing (peer dropped mid-transfer)."""
    db = Database.open(":memory:")
    out = tmp_path / "out"
    out.mkdir()
    (out / "good.flac").write_bytes(b"AUDIO")
    (out / "husk.flac").write_bytes(b"")
    entries = [
        IndexEntry(filepath="good.flac", artist="Bicep", title="Glue", album=None,
                   state="1", succeeded=True),
        IndexEntry(filepath="husk.flac", artist="Bicep", title="Opal", album=None,
                   state="1", succeeded=True),
    ]

    added, failed, ids = _record_index(
        db, entries, index_path=out / "i.csv", output_dir=out, playlist_id=None
    )

    assert added == 1 and failed == 1 and len(ids) == 1
    assert db.get_track(ids[0]).title == "Glue"
    assert (out / "husk.flac").exists()  # left on disk; we only decline to register it


def test_render_invocation_skips_existing_by_tag(tmp_path: Path) -> None:
    """Default skip-mode is sockseek's own per-source index, which cannot see
    the rest of the library — so every playlist re-downloads what we own."""
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=WatchlistEntry(source="spotify://playlist/x"),
        settings=_settings(tmp_path),
        secrets=Secrets(),
        output_dir=tmp_path / "out",
        index_path=tmp_path / "i.csv",
    )
    assert "--no-skip-existing" not in inv.argv
    where = inv.argv.index("--skip-mode-output-dir")
    assert inv.argv[where + 1] == "tag"


def test_render_invocation_points_skip_check_at_the_whole_library(tmp_path: Path) -> None:
    """The output dir is not enough: sockseek's name-format puts a playlist's
    downloads in a subfolder, and ingest empties it again every run."""
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=WatchlistEntry(source="spotify://playlist/x"),
        settings=_settings(tmp_path),
        secrets=Secrets(),
        output_dir=tmp_path / "out",
        index_path=tmp_path / "i.csv",
    )
    where = inv.argv.index("--skip-music-dir")
    assert inv.argv[where + 1] == str(tmp_path / "lib")  # the library, not the job folder
    mode = inv.argv.index("--skip-mode-music-dir")
    assert inv.argv[mode + 1] == "tag"  # its default is `name`, which our layout defeats


def test_render_invocation_extra_args_can_override_skip_mode(tmp_path: Path) -> None:
    # extra_args land last, so the user keeps the final word on our default.
    settings = Settings.model_validate({
        "library": {"path": str(tmp_path)},
        "sync": {"extra_args": ["--skip-mode-output-dir", "name"]},
    })
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=WatchlistEntry(source="q"),
        settings=settings,
        secrets=Secrets(),
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    assert inv.argv[-2:] == ["--skip-mode-output-dir", "name"]


def test_render_invocation_extra_args_last(tmp_path: Path) -> None:
    settings = Settings.model_validate(
        {"library": {"path": str(tmp_path)}, "sync": {"extra_args": ["--fast-search", "--debug"]}}
    )
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=WatchlistEntry(source="q"),
        settings=settings,
        secrets=Secrets(),
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    assert inv.argv[-2:] == ["--fast-search", "--debug"]


def test_render_invocation_credentials_never_in_argv(tmp_path: Path) -> None:
    secrets = Secrets(slsk_user="dj", slsk_pass="hunter2")
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=WatchlistEntry(source="q"),
        settings=_settings(tmp_path),
        secrets=secrets,
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    # Secrets must never appear in argv (they leak into shell history, §12).
    assert "hunter2" not in inv.argv and "dj" not in inv.argv
    # They ride in the throwaway --config file instead.
    assert "--config" in inv.argv
    assert inv.config_text is not None
    assert "username = dj" in inv.config_text and "password = hunter2" in inv.config_text


def test_render_invocation_spotify_creds_ride_in_config(tmp_path: Path) -> None:
    secrets = Secrets(
        slsk_user="dj",
        slsk_pass="hunter2",
        spotify_client_id="cid",
        spotify_client_secret="csec",
        spotify_refresh_token="rtok",
    )
    inv = render_invocation(
        binary=Path("/bin/sockseek"),
        entry=WatchlistEntry(source="https://open.spotify.com/playlist/p"),
        settings=_settings(tmp_path),
        secrets=secrets,
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    for secret in ("cid", "csec", "rtok"):
        assert secret not in inv.argv  # never argv
    assert inv.config_text is not None
    assert "spotify-id = cid" in inv.config_text
    assert "spotify-secret = csec" in inv.config_text
    assert "spotify-refresh = rtok" in inv.config_text


def test_render_invocation_no_config_without_credentials(tmp_path: Path) -> None:
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=WatchlistEntry(source="q"),
        settings=_settings(tmp_path),
        secrets=Secrets(),
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    assert "--config" not in inv.argv
    assert inv.config_text is None and inv.config_path is None


def test_run_sync_writes_then_removes_0600_credential_config(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    entries = [WatchlistEntry(source="spotify://p1")]
    index_csv = "filepath,artist,title,state\na.flac,Bicep,Apricots,Downloaded\n"

    seen: dict[str, object] = {}

    def runner(argv: list[str], *, cwd=None) -> int:
        # While sldl runs, the config file exists with 0600 perms and holds creds.
        cfg = Path(argv[argv.index("--config") + 1])
        seen["existed"] = cfg.exists()
        seen["mode"] = cfg.stat().st_mode & 0o777
        seen["had_secret"] = "hunter2" in cfg.read_text()
        out = Path(argv[argv.index("--output-dir") + 1])
        (out / "a.flac").write_bytes(b"X")
        Path(argv[argv.index("--index-path") + 1]).write_text(index_csv, encoding="utf-8")
        seen["cfg_path"] = cfg
        return 0

    run_sync(
        db,
        settings=settings,
        entries=entries,
        secrets=Secrets(slsk_user="dj", slsk_pass="hunter2"),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )

    assert seen["existed"] is True
    assert seen["mode"] == 0o600
    assert seen["had_secret"] is True
    # Cleaned up afterwards — secrets don't linger on disk.
    assert not Path(seen["cfg_path"]).exists()  # type: ignore[arg-type]


def test_render_invocation_per_source_override(tmp_path: Path) -> None:
    entry = WatchlistEntry(source="q", overrides={"preferred_format": "mp3"})
    inv = render_invocation(
        binary=Path("/bin/sldl"),
        entry=entry,
        settings=_settings(tmp_path),
        secrets=Secrets(),
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    assert "mp3" in inv.argv and "flac" not in inv.argv


# --------------------------------------------------------------------------- #
# Index parsing
# --------------------------------------------------------------------------- #

_INDEX_CSV = """filepath,artist,album,title,state
song_a.flac,Bicep,Isles,Apricots,Downloaded
song_b.mp3,Four Tet,Sixteen Oceans,Baby,Downloaded
,Unknown,,Missing,Failed
song_c.flac,Jamie xx,In Waves,Treat Each Other Right,NotFound
"""


def test_parse_index_flags_success_and_failure() -> None:
    entries = parse_index(_INDEX_CSV)
    # The blank-filepath row is skipped entirely.
    assert len(entries) == 3
    by_path = {e.filepath: e for e in entries}
    assert by_path["song_a.flac"].succeeded is True
    assert by_path["song_a.flac"].artist == "Bicep"
    assert by_path["song_c.flac"].succeeded is False


def test_parse_index_tolerates_column_aliases() -> None:
    csv_text = "path,track,status\nx.flac,Some Title,completed\n"
    entries = parse_index(csv_text)
    assert entries[0].filepath == "x.flac"
    assert entries[0].title == "Some Title"
    assert entries[0].succeeded is True


# --------------------------------------------------------------------------- #
# Full sync (sldl execution mocked)
# --------------------------------------------------------------------------- #


def _make_runner(downloads: dict[str, bytes], index_csv: str, returncode: int = 0):
    """A fake sldl: drops files into output_dir and writes the index csv."""

    def runner(argv: list[str], *, cwd=None) -> int:
        output_dir = Path(argv[argv.index("--output-dir") + 1])
        index_path = Path(argv[argv.index("--index-path") + 1])
        for name, data in downloads.items():
            (output_dir / name).write_bytes(data)
        index_path.write_text(index_csv, encoding="utf-8")
        return returncode

    return runner


def test_parse_index_v3_numeric_states_and_album_rows() -> None:
    # Real v3.0.5 format: filepath,artist,album,title,length,tracktype,state,failurereason
    csv_text = (
        "filepath,artist,album,title,length,tracktype,state,failurereason\n"
        "./library/Glue,Bicep,Glue,,-1,1,1,0\n"
        "./library/A - B.flac,A,,B,201,0,1,0\n"
        "./x.flac,X,,Y,100,0,2,1\n"
        "./y.flac,X,,Z,100,0,3,0\n"
    )
    entries = parse_index(csv_text)
    assert [e.succeeded for e in entries] == [True, True, False, True]  # 3 = AlreadyExists
    assert [e.is_album for e in entries] == [True, False, False, False]


def test_download_source_expands_album_folder(tmp_path: Path) -> None:
    # An album row's filepath is a folder relative to the INDEX file's dir.
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    out = tmp_path / "out"

    def runner(argv: list[str], *, cwd=None) -> int:
        output_dir = Path(argv[argv.index("--output-dir") + 1])
        index_path = Path(argv[argv.index("--index-path") + 1])
        album_dir = output_dir / "Glue"
        album_dir.mkdir(parents=True, exist_ok=True)
        (album_dir / "01 Glue.flac").write_bytes(b"ONE")
        (album_dir / "cover.jpg").write_bytes(b"IMG")  # non-audio must be skipped
        rel = "./" + str(album_dir.relative_to(index_path.parent))
        index_path.write_text(
            "filepath,artist,album,title,length,tracktype,state,failurereason\n"
            f"{rel},Bicep,Glue,,-1,1,1,0\n",
            encoding="utf-8",
        )
        return 0

    from selecta.sync import download_source

    result = download_source(
        db,
        entry=WatchlistEntry(source="Bicep - Glue"),
        settings=settings,
        secrets=Secrets(),
        binary=tmp_path / "sockseek",
        output_dir=out,
        index_path=tmp_path / "_q.csv",  # index parent = tmp_path; out/ is beneath it
        runner=runner,
    )
    assert result.added == 1 and result.failed_tracks == 0
    tracks = db.tracks_by_status(TrackStatus.DOWNLOADED)
    assert len(tracks) == 1
    assert tracks[0].filepath.endswith("01 Glue.flac")
    assert tracks[0].artist == "Bicep"


def test_render_invocation_song_mode_for_plain_queries(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    plain = render_invocation(
        binary=Path("/bin/sockseek"),
        entry=WatchlistEntry(source="Bicep - Glue"),
        settings=settings,
        secrets=Secrets(),
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    assert "--song" in plain.argv  # v3 defaults bare strings to album mode
    playlist = render_invocation(
        binary=Path("/bin/sockseek"),
        entry=WatchlistEntry(source="https://open.spotify.com/playlist/x"),
        settings=settings,
        secrets=Secrets(),
        output_dir=tmp_path,
        index_path=tmp_path / "i.csv",
    )
    assert "--song" not in playlist.argv


def test_run_sync_ingests_downloads(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    entries = [WatchlistEntry(source="spotify://p1", name="P1")]
    index_csv = "filepath,artist,title,state\na.flac,Bicep,Apricots,Downloaded\n"
    runner = _make_runner({"a.flac": b"FLACDATA"}, index_csv)

    summary = run_sync(
        db,
        settings=settings,
        entries=entries,
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )

    assert summary.added == 1 and summary.failed == 0
    tracks = db.tracks_by_status(TrackStatus.DOWNLOADED)
    assert len(tracks) == 1
    assert tracks[0].artist == "Bicep" and tracks[0].format == "flac"
    # Sync run recorded.
    last = db.last_sync_run()
    assert last is not None and last.added == 1


def test_run_sync_skips_poll_only_feeds(tmp_path: Path) -> None:
    # A local .txt list must never be handed to sockseek as a search string.
    db = Database.open(":memory:")
    lst = tmp_path / "set.txt"
    lst.write_text("Bicep - Glue\n", encoding="utf-8")
    calls: list[list[str]] = []

    def runner(argv: list[str], *, cwd=None) -> int:
        calls.append(argv)
        return 0

    summary = run_sync(
        db,
        settings=_settings(tmp_path),
        entries=[WatchlistEntry(source=str(lst), name=None)],
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )
    assert calls == []
    assert summary.added == 0 and summary.failed == 0


def test_run_sync_is_idempotent_on_rerun(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    entries = [WatchlistEntry(source="spotify://p1")]
    index_csv = "filepath,artist,title,state\na.flac,Bicep,Apricots,Downloaded\n"
    runner = _make_runner({"a.flac": b"SAME-BYTES"}, index_csv)
    common = dict(
        settings=settings,
        entries=entries,
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )

    run_sync(db, **common)
    run_sync(db, **common)  # identical content -> same hash -> no duplicate row
    assert db.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1


def test_run_sync_counts_failures(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    entries = [WatchlistEntry(source="q")]
    index_csv = (
        "filepath,artist,title,state\n"
        "ok.flac,A,Good,Downloaded\n"
        "bad.flac,B,Bad,NotFound\n"
    )
    runner = _make_runner({"ok.flac": b"OK"}, index_csv)  # bad.flac never written
    summary = run_sync(
        db,
        settings=settings,
        entries=entries,
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )
    assert summary.added == 1
    assert summary.failed == 1


def test_run_sync_nonzero_exit_counts_source_once(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    entries = [WatchlistEntry(source="spotify://p1")]
    # sldl crashes (rc=2) after downloading one track; the partial index parses.
    index_csv = "filepath,artist,title,state\nok.flac,A,Good,Downloaded\n"
    runner = _make_runner({"ok.flac": b"OK"}, index_csv, returncode=2)
    summary = run_sync(
        db,
        settings=settings,
        entries=entries,
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )
    assert summary.added == 1  # partial result still ingested
    assert summary.sources_failed == 1
    assert summary.failed == 1  # the crash counts once, not per track
    assert summary.per_source[0].process_failed is True


def test_run_sync_records_membership(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    settings = _settings(tmp_path)
    entries = [WatchlistEntry(source="spotify://p1", name="Crate")]
    index_csv = "filepath,artist,title,state\na.flac,Bicep,Apricots,Downloaded\n"
    runner = _make_runner({"a.flac": b"X"}, index_csv)
    run_sync(
        db,
        settings=settings,
        entries=entries,
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=tmp_path / "out",
        runner=runner,
    )
    playlist_id = db.upsert_playlist("spotify://p1")
    assert len(db.tracks_in_playlist(playlist_id)) == 1


# --------------------------------------------------------------------------- #
# Index files follow the source, not its position in the watchlist
# --------------------------------------------------------------------------- #


def test_index_filename_is_stable_and_distinct() -> None:
    a = "https://open.spotify.com/playlist/aaa"
    b = "https://open.spotify.com/playlist/bbb"
    assert index_filename(a) == index_filename(a)  # stable across runs
    assert index_filename(a) != index_filename(b)
    assert index_filename(a).endswith(".csv")


def test_reordering_the_watchlist_does_not_reuse_another_sources_index(
    tmp_path: Path,
) -> None:
    """The bug this guards: positional names (_index_0.csv) get reassigned.

    With a positional name, swapping two watchlist entries hands playlist B the
    index sockseek wrote for playlist A, and A's still-present downloads get
    recorded as members of B.
    """
    first = WatchlistEntry(source="https://open.spotify.com/playlist/aaa")
    second = WatchlistEntry(source="https://open.spotify.com/playlist/bbb")

    seen: list[Path] = []

    def spy_runner(argv: list[str], *, cwd: Path | None = None) -> int:
        seen.append(Path(argv[argv.index("--index-path") + 1]))
        return 0

    db = Database.open(":memory:")
    settings = Settings.model_validate({"library": {"path": str(tmp_path / "lib")}})
    common = dict(
        settings=settings, secrets=Secrets(), binary=tmp_path / "sockseek",
        output_dir=tmp_path / "dl", work_dir=tmp_path / "work", runner=spy_runner,
    )
    run_sync(db, entries=[first, second], **common)  # type: ignore[arg-type]
    run_sync(db, entries=[second, first], **common)  # type: ignore[arg-type]

    # Each source kept its own index file across the reorder.
    assert seen[0] == seen[3], "first source must keep its index after reordering"
    assert seen[1] == seen[2], "second source must keep its index after reordering"
    assert seen[0] != seen[1]
