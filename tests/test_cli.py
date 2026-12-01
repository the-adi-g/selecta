"""CLI paths via Typer's CliRunner. Nothing here touches the network."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import track
from selecta.cli import _select_entries, app
from selecta.config import WatchlistEntry, resolve_paths
from selecta.db import Database

runner = CliRunner()
URL = "https://open.spotify.com/playlist/p1"


@pytest.fixture
def env(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    """A config dir with a minimal settings.yaml + a data dir, plus the flags."""
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir()
    (config_dir / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    flags = ["--config", str(config_dir), "--data", str(data_dir)]
    return config_dir, data_dir, flags


def _db(data_dir: Path) -> Database:
    return Database.open(resolve_paths(data_dir=data_dir).db_path)


def test_help_lists_exactly_the_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("add", "unwatch", "enqueue", "sync", "ingest", "dedup", "run", "status",
                "history", "prune", "serve", "app", "spotify-auth", "doctor", "init",
                "guide"):
        assert cmd in result.output
    for gone in ("analyze", "import", "scan"):
        assert f" {gone} " not in result.output


def test_guide_needs_no_config() -> None:
    result = runner.invoke(app, ["guide"])
    assert result.exit_code == 0
    for needle in ("init", "spotify-auth", "enqueue", "extra_args"):
        assert needle in result.output


def test_add_writes_watchlist_once(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, _data, flags = env
    first = runner.invoke(app, [*flags, "add", URL, "--name", "Inbox"])
    again = runner.invoke(app, [*flags, "add", URL])
    assert first.exit_code == 0 and "Watching" in first.output
    assert "1 playlist(s)" in again.output
    assert URL in (config_dir / "watchlist.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("source", ["Bicep - Glue", "https://open.spotify.com/track/x"])
def test_add_rejects_anything_but_a_playlist(
    env: tuple[Path, Path, list[str]], source: str
) -> None:
    config_dir, _data, flags = env
    result = runner.invoke(app, [*flags, "add", source])
    assert result.exit_code == 2 and "enqueue" in result.output
    assert not (config_dir / "watchlist.yaml").exists()


def test_status_on_empty_db(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "status"])
    assert result.exit_code == 0
    assert "wanted" in result.output and "No download runs yet" in result.output


def test_status_lists_misses_and_dropped_tracks(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    with _db(data_dir) as db:
        miss = db.add_wanted(track("Rare", artists=("Nobody",)))
        db.record_attempt(miss, "no matching results")
        kept = db.add_wanted(track("Glue", artists=("Bicep",)))
        db.record_download(kept, filepath="/g.flac", content_hash="h", format="flac")
        db.mark_ready(kept, filepath="/g.flac", content_hash="h")
        pid = db.upsert_playlist(URL, "Warmup")
        db.add_membership(pid, kept)
        db.mark_membership_removed(pid, kept)
    result = runner.invoke(app, [*flags, "status"])
    assert "Nobody - Rare" in result.output and "no matching results" in result.output
    assert "Bicep - Glue" in result.output and "Warmup" in result.output


def test_run_on_an_empty_watchlist_touches_nothing(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "run"])
    assert result.exit_code == 0, result.output
    assert "Watchlist is empty" in result.output and "Dedup:" in result.output


def test_sync_without_spotify_login_explains(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, _data, flags = env
    runner.invoke(app, [*flags, "add", URL])
    result = runner.invoke(app, [*flags, "sync"])
    assert result.exit_code == 0
    assert "Can't read Spotify" in result.output and "SPOTIFY_CLIENT_ID" in result.output


def test_ingest_with_nothing_to_do(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "ingest"])
    assert result.exit_code == 0 and "Nothing waiting" in result.output


def test_enqueue_without_spotify_is_a_clear_error(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "enqueue", "Bicep - Glue"])
    assert result.exit_code == 2 and "SPOTIFY_CLIENT_ID" in result.output


def test_enqueue_queues_through_spotify(
    env: tuple[Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import selecta.spotify as spotify
    from conftest import FakeSpotify

    glue = track("Glue", artists=("Bicep",))
    monkeypatch.setattr(spotify, "connect", lambda _s: FakeSpotify(search={"bicep glue": glue}))
    _config, data_dir, flags = env
    first = runner.invoke(app, [*flags, "enqueue", "bicep glue"])
    again = runner.invoke(app, [*flags, "enqueue", "bicep glue"])
    assert "Queued" in first.output and "Bicep - Glue" in first.output
    assert "Already have it" in again.output
    with _db(data_dir) as db:
        (row,) = db.all_tracks()
        assert row.manual


def test_unwatch_marks_memberships(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    runner.invoke(app, [*flags, "add", URL, "--name", "Inbox"])
    with _db(data_dir) as db:
        pid = db.upsert_playlist(URL, "Inbox")
        tid = db.add_wanted(track("Glue"))
        db.record_download(tid, filepath="/g.flac", content_hash="h", format="flac")
        db.add_membership(pid, tid)
    result = runner.invoke(app, [*flags, "unwatch", "inbox"])
    assert result.exit_code == 0 and "Marked 1 track(s)" in result.output
    with _db(data_dir) as db:
        assert db.tracks_in_playlist(pid, active_only=True) == []


def test_unwatch_unknown_source_exits_2(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    assert runner.invoke(app, [*flags, "unwatch", "nope"]).exit_code == 2


def test_prune_deletes_only_tracks_every_playlist_dropped(
    env: tuple[Path, Path, list[str]], tmp_path: Path
) -> None:
    _config, data_dir, flags = env
    gone, kept = tmp_path / "gone.flac", tmp_path / "kept.flac"
    for p in (gone, kept):
        p.write_bytes(p.name.encode())
    with _db(data_dir) as db:
        pid = db.upsert_playlist(URL, "P")
        for title, path in (("Gone", gone), ("Kept", kept)):
            tid = db.add_wanted(track(title))
            db.record_download(tid, filepath=str(path), content_hash=title, format="flac")
            db.mark_ready(tid, filepath=str(path), content_hash=title)
            db.add_membership(pid, tid)
            if title == "Gone":
                db.mark_membership_removed(pid, tid)
    result = runner.invoke(app, [*flags, "prune", "--yes"])
    assert result.exit_code == 0 and "1 file(s) deleted" in result.output
    assert not gone.exists() and kept.exists()


def test_an_old_database_is_a_friendly_error(env: tuple[Path, Path, list[str]]) -> None:
    import sqlite3

    _config, data_dir, flags = env
    data_dir.mkdir()
    conn = sqlite3.connect(resolve_paths(data_dir=data_dir).db_path)
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version VALUES (9)")
    conn.commit()
    conn.close()
    result = runner.invoke(app, [*flags, "status"])
    assert result.exit_code == 2 and "pipeline.db" in result.output


def test_missing_config_is_friendly_error(tmp_path: Path) -> None:
    flags = ["--config", str(tmp_path / "nope"), "--data", str(tmp_path / "d")]
    result = runner.invoke(app, [*flags, "sync"])
    assert result.exit_code == 2 and "No config found" in result.output


def test_invalid_config_is_friendly_error(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.yaml").write_text("schedule:\n  mode: banana\n", encoding="utf-8")
    result = runner.invoke(app, ["--config", str(config_dir), "sync"])
    assert result.exit_code == 2 and "Configuration error" in result.output


def test_doctor_provisions_downloader(
    env: tuple[Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import selecta.sync as sync_mod

    _config, _data, flags = env
    calls: list[Path] = []

    def fake_ensure(bin_dir: Path, *, release: str = "x") -> Path:
        calls.append(bin_dir)
        bin_dir.mkdir(parents=True, exist_ok=True)
        target = bin_dir / f"sockseek-{release}"
        target.write_bytes(b"BIN")
        return target

    monkeypatch.setattr(sync_mod, "ensure_sldl", fake_ensure)
    result = runner.invoke(app, [*flags, "doctor"])
    assert calls and "sockseek" in result.output


def test_sync_source_filter() -> None:
    entries = [WatchlistEntry(source=URL, name="Inbox"), WatchlistEntry(source="x")]
    assert _select_entries(entries, " inbox ") == entries[:1]
    assert _select_entries(entries, URL) == entries[:1]
    import typer

    with pytest.raises(typer.Exit):
        _select_entries(entries, "nope")


def _no_bind(*_a: object) -> object:
    raise AssertionError("must not bind")


def test_app_reopens_a_running_copy(
    env: tuple[Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    from selecta.web import launch
    from selecta.web.server import load_or_create_token

    _config, data_dir, flags = env
    opened: list[str] = []
    monkeypatch.setattr(launch, "probe", lambda _port: "ours")
    monkeypatch.setattr(launch, "make_server", _no_bind)
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    result = runner.invoke(app, [*flags, "app"])
    assert result.exit_code == 0
    token = load_or_create_token(resolve_paths(data_dir=data_dir))
    assert opened == [launch.app_url(8765, token)]


def test_app_refuses_a_port_another_program_holds(
    env: tuple[Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    from selecta.web import launch

    _config, _data, flags = env
    monkeypatch.setattr(launch, "probe", lambda _port: "other")
    monkeypatch.setattr(launch, "make_server", _no_bind)
    monkeypatch.setattr(webbrowser, "open", lambda _url: pytest.fail("opened a browser"))
    result = runner.invoke(app, [*flags, "app"])
    assert result.exit_code == 1
    assert (
        "Port 8765 is being used by another program. "
        "Close it (or restart your computer) and try again."
    ) in result.output


def test_dispatch_without_settings_is_a_plain_error(tmp_path: Path) -> None:
    from selecta.cli import AppContext, _make_dispatch

    paths = resolve_paths(tmp_path / "config", tmp_path / "data")
    dispatch = _make_dispatch(AppContext(paths=paths, verbose=False))
    with pytest.raises(RuntimeError, match="Finish setting up"):
        dispatch("run")


def test_serve_starts_without_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from selecta.web import server as web_server

    served: list[object] = []

    class Server:
        def serve_forever(self) -> None:
            served.append(self)
            raise KeyboardInterrupt

        def server_close(self) -> None:
            pass

    monkeypatch.setattr(web_server, "make_server", lambda *_a: Server())
    flags = ["--config", str(tmp_path / "nope"), "--data", str(tmp_path / "d")]
    result = runner.invoke(app, [*flags, "serve"])
    assert result.exit_code == 0 and served


def test_dispatch_with_broken_settings_is_one_plain_sentence(tmp_path: Path) -> None:
    from selecta.cli import AppContext, _make_dispatch

    paths = resolve_paths(tmp_path / "config", tmp_path / "data")
    paths.config_dir.mkdir(parents=True)
    paths.settings_file.write_text("schedule:\n  mode: banana\n", encoding="utf-8")
    dispatch = _make_dispatch(AppContext(paths=paths, verbose=False))
    with pytest.raises(RuntimeError) as caught:
        dispatch("run")
    message = str(caught.value)
    assert "\n" not in message and "Fix or delete it" in message
    assert "banana" not in message and "Invalid configuration" not in message


def test_console_log_is_one_line_per_error_but_the_file_keeps_the_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The launcher window shows the console log; a traceback there reads as a
    crash. The log file keeps everything for whoever debugs it."""
    import logging

    from selecta import APP_NAME
    from selecta.cli import _configure_logging

    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    log_file = tmp_path / "logs" / "app.log"
    try:
        _configure_logging(False, log_file)
        try:
            raise OSError("the drive went away\nsecond line")
        except OSError:
            logging.getLogger(f"{APP_NAME}.web").exception("POST /api/open-folder failed")
        for handler in root.handlers:
            handler.flush()
        console = capsys.readouterr().err
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
    assert "Traceback" not in console
    assert console.count("\n") == 1
    assert "POST /api/open-folder failed (OSError: the drive went away)" in console
    logged = log_file.read_text(encoding="utf-8")
    assert "Traceback (most recent call last)" in logged and "second line" in logged
