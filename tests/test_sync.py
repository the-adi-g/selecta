"""sockseek: provisioning, the request CSV, invocation, index parsing, and a run.

Everything that would touch the network (binary download, sockseek itself) is
faked. No real Soulseek, no real downloads.
"""

from __future__ import annotations

import csv
import io
import os
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest

from conftest import FakeSockseek, track
from selecta.config import Secrets, Settings
from selecta.db import Database, Track, TrackStatus
from selecta.hashing import hash_bytes
from selecta.sync import (
    SldlError,
    detect_platform,
    download_wanted,
    ensure_sldl,
    parse_index,
    render_invocation,
    sldl_asset_name,
    sldl_asset_url,
    write_request_csv,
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
    if os.name == "posix":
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
# Request CSV + invocation
# --------------------------------------------------------------------------- #


def _wanted(db: Database, *tracks_: object) -> list[Track]:
    for t in tracks_:
        db.add_wanted(t)  # type: ignore[arg-type]
    return db.tracks_by_status(TrackStatus.WANTED)


def test_request_csv_carries_primary_artist_title_album_and_seconds(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    rows = _wanted(
        db,
        track("Glue", artists=("Bicep", "Hammer"), album="Bicep", duration_ms=269_400),
        track("No Length", duration_ms=None, album=None),
    )
    path = tmp_path / "req.csv"
    by_key = write_request_csv(path, rows)
    with path.open(newline="") as fh:
        written = list(csv.DictReader(fh))
    assert written[0] == {"Artist": "Bicep", "Title": "Glue", "Album": "Bicep", "Length": "269"}
    assert written[1] == {"Artist": "Artist", "Title": "No Length", "Album": "", "Length": ""}
    assert len(by_key) == 2


def test_request_csv_quotes_awkward_names(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    rows = _wanted(db, track('Say "Hi", Then Go', artists=("A, B & C",)))
    path = tmp_path / "req.csv"
    write_request_csv(path, rows)
    with path.open(newline="") as fh:
        (row,) = list(csv.DictReader(fh))
    assert row["Title"] == 'Say "Hi", Then Go' and row["Artist"] == "A, B & C"


def test_request_csv_defers_an_indistinguishable_second_row(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    rows = _wanted(db, track("Glue", spotify_id="a"), track("GLUE!", spotify_id="b"))
    assert len(write_request_csv(tmp_path / "req.csv", rows)) == 1


def test_invocation_is_a_csv_of_songs_with_required_formats(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    inv = render_invocation(
        binary=Path("/bin/sockseek"), request_csv=tmp_path / "req.csv", settings=settings,
        secrets=Secrets(), output_dir=tmp_path / "out", index_path=tmp_path / "idx.csv",
    )
    argv = inv.argv
    assert argv[:2] == [str(Path("/bin/sockseek")), str(tmp_path / "req.csv")]
    assert argv[argv.index("--input-type") + 1] == "csv"
    assert argv[argv.index("--format") + 1] == "flac,mp3"  # never WAV/AIFF/AAC
    assert argv[argv.index("--pref-format") + 1] == "flac"
    assert argv[argv.index("--length-tol") + 1] == "3"
    assert not any("spotify" in a for a in argv)  # sockseek never talks to Spotify


def test_credentials_ride_in_the_config_file_never_argv(tmp_path: Path) -> None:
    secrets = Secrets(slsk_user="dj", slsk_pass="hunter2", spotify_client_secret="nope")
    inv = render_invocation(
        binary=Path("/bin/sockseek"), request_csv=tmp_path / "r.csv",
        settings=_settings(tmp_path), secrets=secrets, output_dir=tmp_path,
        index_path=tmp_path / "idx.csv",
    )
    assert "hunter2" not in " ".join(inv.argv)
    assert inv.config_text == "username = dj\npassword = hunter2\n"  # no Spotify lines
    assert inv.argv[inv.argv.index("--config") + 1] == str(inv.config_path)


def test_no_config_file_without_credentials(tmp_path: Path) -> None:
    inv = render_invocation(
        binary=Path("/bin/sockseek"), request_csv=tmp_path / "r.csv",
        settings=_settings(tmp_path), secrets=Secrets(), output_dir=tmp_path,
        index_path=tmp_path / "idx.csv",
    )
    assert inv.config_path is None and "--config" not in inv.argv


def test_extra_args_come_last(tmp_path: Path) -> None:
    settings = Settings.model_validate(
        {"library": {"path": str(tmp_path)}, "sync": {"extra_args": ["--length-tol", "10"]}}
    )
    inv = render_invocation(
        binary=Path("/bin/sockseek"), request_csv=tmp_path / "r.csv", settings=settings,
        secrets=Secrets(), output_dir=tmp_path, index_path=tmp_path / "idx.csv",
    )
    assert inv.argv[-2:] == ["--length-tol", "10"]


# --------------------------------------------------------------------------- #
# Index parsing
# --------------------------------------------------------------------------- #


def test_parse_index_reads_v3_rows() -> None:
    text = (
        "filepath,artist,album,title,length,tracktype,state,failurereason\n"
        '"./a/Bicep - Glue.flac",Bicep,Bicep,Glue,269,0,1,0\n'
        ",Bicep,,Atlas,-1,0,2,10\n"
        ",Bicep,,Apricots,-1,0,4,9\n"
        '"./b.flac",X,,Y,1,0,3,0\n'
    )
    done, failed, stale, exists = parse_index(text)
    assert done.succeeded and done.title == "Glue" and done.filepath.endswith("Glue.flac")
    assert not failed.succeeded and failed.failure_reason == "no matching results"
    assert not stale.succeeded and stale.failure_reason == "no search results"
    assert exists.succeeded  # AlreadyExists counts as delivered


# --------------------------------------------------------------------------- #
# The download run (FakeSockseek writes synthetic clips + an index)
# --------------------------------------------------------------------------- #


def _download(tmp_path: Path, db: Database, runner: FakeSockseek, **kw: object):
    return download_wanted(
        db,
        db.tracks_by_status(TrackStatus.WANTED),
        settings=_settings(tmp_path),
        secrets=kw.get("secrets", Secrets(slsk_user="dj", slsk_pass="pw")),  # type: ignore[arg-type]
        binary=Path("/bin/sockseek"),
        staging_dir=tmp_path / "lib" / ".incoming",
        work_dir=tmp_path / "data",
        runner=runner,
    )


def test_one_run_downloads_every_wanted_track_and_notes_misses(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    _wanted(db, track("Glue"), track("Atlas"), track("Ghost"))
    runner = FakeSockseek(missing={"Ghost"})

    summary = _download(tmp_path, db, runner)

    assert len(runner.calls) == 1  # one sockseek run, one Soulseek login
    assert (summary.downloaded, summary.missed) == (2, 1)
    by_title = {t.title: t for t in db.all_tracks()}
    assert by_title["Glue"].status == TrackStatus.DOWNLOADED
    assert Path(by_title["Glue"].filepath or "").is_file()
    assert by_title["Ghost"].status == TrackStatus.WANTED
    assert (by_title["Ghost"].attempts, by_title["Ghost"].note) == (1, "no matching results")


def test_the_credential_file_exists_only_during_the_run(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    _wanted(db, track("Glue"))
    runner = FakeSockseek()
    _download(tmp_path, db, runner)
    assert runner.config_seen == ["username = dj\npassword = pw\n"]
    assert not list((tmp_path / "data").glob("*.conf"))


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_the_config_file_is_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import selecta.sync as sync

    modes: list[int] = []
    real = sync._write_credential_config

    def spy(invocation: sync.Invocation) -> None:
        real(invocation)
        assert invocation.config_path is not None
        modes.append(stat.S_IMODE(invocation.config_path.stat().st_mode))

    monkeypatch.setattr(sync, "_write_credential_config", spy)
    db = Database.open(":memory:")
    _wanted(db, track("Glue"))
    _download(tmp_path, db, FakeSockseek())
    assert modes == [0o600]


def test_an_empty_file_is_a_miss_and_is_removed(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    _wanted(db, track("Glue"))
    summary = _download(tmp_path, db, FakeSockseek(empty={"Glue"}))
    (row,) = db.all_tracks()
    assert summary.missed == 1 and row.status == TrackStatus.WANTED and row.note == "empty file"
    assert not list((tmp_path / "lib").rglob("*.flac"))


def test_byte_identical_deliveries_keep_one_track(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    pid = db.upsert_playlist("spotify:playlist:p")
    for t in (track("Glue"), track("Glue Again")):
        db.add_membership(pid, db.add_wanted(t))
    summary = _download(tmp_path, db, FakeSockseek(same_bytes=True))
    assert (summary.downloaded, summary.duplicates) == (1, 1)
    (kept,) = db.all_tracks()
    assert [t.id for t in db.tracks_in_playlist(pid)] == [kept.id]
    assert len(list((tmp_path / "lib").rglob("*.flac"))) == 1


def test_a_crashed_run_leaves_unanswered_rows_wanted(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    _wanted(db, track("Glue"))

    def crash(argv: list[str], *, cwd: Path | None = None) -> int:
        return 3  # died before writing an index

    summary = download_wanted(
        db, db.tracks_by_status(TrackStatus.WANTED), settings=_settings(tmp_path),
        secrets=Secrets(), binary=Path("/bin/sockseek"), staging_dir=tmp_path / "in",
        work_dir=tmp_path / "data", runner=crash,
    )
    (row,) = db.all_tracks()
    assert summary.process_rc == 3 and summary.missed == 1
    assert row.status == TrackStatus.WANTED and row.note == "sockseek exited 3"


def test_each_run_starts_from_a_fresh_index(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    _wanted(db, track("Glue"))
    _download(tmp_path, db, FakeSockseek(missing={"Glue"}))
    runner = FakeSockseek()
    _download(tmp_path, db, runner)  # the miss is retried, not remembered by sockseek
    assert [r["Title"] for r in runner.requests[0]] == ["Glue"]
    assert db.all_tracks()[0].status == TrackStatus.DOWNLOADED


def test_nothing_wanted_means_no_run(tmp_path: Path) -> None:
    runner = FakeSockseek()
    assert _download(tmp_path, Database.open(":memory:"), runner).downloaded == 0
    assert runner.calls == []


# --------------------------------------------------------------------------- #
# The 320 kbps floor (FLAC, or MP3 at 320 — nothing less)
# --------------------------------------------------------------------------- #


def test_the_bitrate_floor_is_passed_as_a_requirement(tmp_path: Path) -> None:
    inv = render_invocation(
        binary=Path("/bin/sockseek"), request_csv=tmp_path / "r.csv",
        settings=_settings(tmp_path), secrets=Secrets(), output_dir=tmp_path,
        index_path=tmp_path / "idx.csv",
    )
    assert inv.argv[inv.argv.index("--min-bitrate") + 1] == "320"
    assert inv.argv[inv.argv.index("--format") + 1] == "flac,mp3"  # no AAC, no WAV


@pytest.mark.parametrize(("kbps", "kept"), [(320, True), (256, False), (None, False)])
def test_a_delivered_mp3_under_320_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kbps: int | None, kept: bool
) -> None:
    # sockseek admits files whose bitrate the peer never advertised; the file
    # itself is measured before it can enter the library.
    import selecta.sync as sync

    monkeypatch.setattr(sync, "bitrate_kbps", lambda _path: kbps)
    db = Database.open(":memory:")
    _wanted(db, track("Glue"))
    summary = _download(tmp_path, db, FakeSockseek(suffix=".mp3"))
    (row,) = db.all_tracks()
    if kept:
        assert summary.downloaded == 1 and row.status == TrackStatus.DOWNLOADED
    else:
        assert summary.missed == 1 and row.status == TrackStatus.WANTED
        assert row.note is not None and "need 320" in row.note
        assert not list((tmp_path / "lib").rglob("*.mp3"))


# --- open-file limit ---------------------------------------------------------
# macOS hands GUI/terminal processes a soft limit of 256 descriptors; sockseek
# (many peer sockets under --desperate) exhausted it and died writing its index.

INF = -1  # stands in for resource.RLIM_INFINITY in these fakes


class _Limits:
    def __init__(self, soft: int, hard: int, *, fail: bool = False) -> None:
        self.soft, self.hard, self.fail = soft, hard, fail

    def get(self) -> tuple[int, int]:
        return self.soft, self.hard

    def set(self, limits: tuple[int, int]) -> None:
        if self.fail:
            raise ValueError("not allowed")
        self.soft, self.hard = limits


def _raise(limits: _Limits, target: int = 10240) -> int | None:
    from selecta.sync import raise_open_file_limit

    return raise_open_file_limit(
        target, getter=limits.get, setter=limits.set, infinity=INF
    )


def test_open_file_limit_is_raised_to_the_target() -> None:
    limits = _Limits(256, INF)
    assert _raise(limits) == 10240
    assert (limits.soft, limits.hard) == (10240, INF)


def test_open_file_limit_never_exceeds_the_hard_limit() -> None:
    limits = _Limits(256, 4096)
    assert _raise(limits) == 4096
    assert limits.hard == 4096


def test_open_file_limit_is_never_lowered() -> None:
    limits = _Limits(1_048_576, INF)
    assert _raise(limits) == 1_048_576
    assert limits.soft == 1_048_576


def test_open_file_limit_failure_is_tolerated() -> None:
    limits = _Limits(256, INF, fail=True)
    assert _raise(limits) == 256


def test_default_runner_passes_carriage_returns_through(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """sockseek redraws its progress line with a bare \\r; turning that into a
    newline would print every redraw on a line of its own. A local child
    process, not a fake: the text-mode translation lives in the real pipe."""
    import sys

    import selecta.sync as sync_mod

    monkeypatch.setattr(sync_mod, "raise_open_file_limit", lambda *a, **k: None)
    script = (
        "import sys; out = sys.stdout.buffer; "
        "out.write(b'10%\\r'); out.flush(); out.write(b'100%\\r\\ndone \\xe2\\x9c\\x93\\n')"
    )
    assert sync_mod.default_runner([sys.executable, "-c", script]) == 0
    assert capsys.readouterr().out == "10%\r100%\r\ndone \u2713\n"


def test_default_runner_raises_the_limit_before_starting_sockseek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    import selecta.sync as sync_mod

    order: list[str] = []
    monkeypatch.setattr(sync_mod, "raise_open_file_limit", lambda *a, **k: order.append("limit"))

    class _Proc:
        def __init__(self, *_a: object, **_k: object) -> None:
            order.append("run")
            self.stdout = _Pipe([b"hello\n"])

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(subprocess, "Popen", _Proc)
    assert sync_mod.default_runner(["sockseek"]) == 0
    assert order == ["limit", "run"]


class _Pipe:
    """A child's raw stdout: each read returns the next chunk, b"" once drained."""

    def __init__(self, chunks: list[bytes | BaseException], events: list[str] | None = None):
        self._chunks = list(chunks)
        self._events = events

    def read(self, _size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        if self._events is not None:
            self._events.append("read")
        chunk = self._chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk


def _fake_popen(monkeypatch: pytest.MonkeyPatch, lines: list[str], rc: int) -> list[str]:
    return _fake_popen_bytes(monkeypatch, [line.encode() for line in lines], rc)


def _fake_popen_bytes(
    monkeypatch: pytest.MonkeyPatch, chunks: list[bytes], rc: int
) -> list[str]:
    import subprocess

    events: list[str] = []

    class _Proc:
        def __init__(self, *_a: object, **_k: object) -> None:
            self.stdout = _Pipe(list(chunks), events)

        def wait(self) -> int:
            events.append("wait")
            return rc

    monkeypatch.setattr(subprocess, "Popen", _Proc)
    monkeypatch.setattr("selecta.sync.raise_open_file_limit", lambda *a, **k: None)
    return events


def test_default_runner_echoes_every_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import selecta.sync as sync_mod

    _fake_popen(monkeypatch, ["one\n", "two\n"], 3)
    assert sync_mod.default_runner(["sockseek"]) == 3
    assert capsys.readouterr().out == "one\ntwo\n"


def test_default_runner_raises_on_a_login_failure_after_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import selecta.sync as sync_mod

    events = _fake_popen(
        monkeypatch, ["starting\n", f"{sync_mod.LOGIN_FAILURE_MARKERS[0]}: x\n", "more\n"], 1
    )
    with pytest.raises(sync_mod.SoulseekLoginError) as info:
        sync_mod.default_runner(["sockseek"])
    assert str(info.value) == "Soulseek didn't accept your username or password."
    assert events == ["read", "read", "read", "wait"]
    assert "more" in capsys.readouterr().out


def test_a_marker_split_across_reads_is_still_seen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import selecta.sync as sync_mod

    marker = sync_mod.LOGIN_FAILURE_MARKERS[0].encode()
    _fake_popen_bytes(
        monkeypatch, [b"progress 1%\rLogin: " + marker[:5], marker[5:] + b" \xff\n"], 1
    )
    with pytest.raises(sync_mod.SoulseekLoginError):
        sync_mod.default_runner(["sockseek"])
    assert capsys.readouterr().out == f"progress 1%\rLogin: {marker.decode()} \ufffd\n"


def test_a_marker_on_an_unterminated_last_line_is_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    import selecta.sync as sync_mod

    _fake_popen(monkeypatch, [sync_mod.LOGIN_FAILURE_MARKERS[1]], 1)
    with pytest.raises(sync_mod.SoulseekLoginError):
        sync_mod.default_runner(["sockseek"])


def test_a_marker_line_in_a_successful_run_keeps_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import selecta.sync as sync_mod

    _fake_popen(monkeypatch, [f"{sync_mod.LOGIN_FAILURE_MARKERS[0]}\n"], 0)
    assert sync_mod.default_runner(["sockseek"]) == 0


def test_default_runner_keeps_draining_when_echo_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import selecta.sync as sync_mod

    events = _fake_popen(monkeypatch, ["a\n", "b\n"], 2)

    class _Bad:
        def write(self, _text: str) -> int:
            raise UnicodeEncodeError("cp1252", "x", 0, 1, "nope")

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sync_mod.sys, "stdout", _Bad())
    assert sync_mod.default_runner(["sockseek"]) == 2
    assert events == ["read", "read", "wait"]


def test_default_runner_kills_and_reaps_the_child_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    import selecta.sync as sync_mod

    events: list[str] = []

    class _Proc:
        def __init__(self, *_a: object, **_k: object) -> None:
            self.stdout = _Pipe([b"x\n", KeyboardInterrupt()])

        def kill(self) -> None:
            events.append("kill")

        def wait(self) -> int:
            events.append("wait")
            return -9

    monkeypatch.setattr(subprocess, "Popen", _Proc)
    monkeypatch.setattr("selecta.sync.raise_open_file_limit", lambda *a, **k: None)
    with pytest.raises(KeyboardInterrupt):
        sync_mod.default_runner(["sockseek"])
    assert events == ["kill", "wait"]
