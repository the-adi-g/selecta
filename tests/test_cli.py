"""CLI happy paths via Typer's CliRunner.

No command under test touches the network; analyze avoids building the
Essentia analyzer unless there is real work.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from selecta import APP_NAME
from selecta.cli import app
from selecta.config import resolve_paths
from selecta.db import Database

runner = CliRunner()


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


# --------------------------------------------------------------------------- #


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("sync", "analyze", "tag", "dedup", "status", "run", "add", "guide", "history",
                "import", "spotify-auth", "prune", "unwatch"):
        assert cmd in result.output


def test_guide_needs_no_config() -> None:
    result = runner.invoke(app, ["guide"])
    assert result.exit_code == 0
    for needle in ("init", "rekordbox", "enqueue", "extra_args"):
        assert needle in result.output


def test_add_writes_watchlist(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, _data, flags = env
    result = runner.invoke(
        app, [*flags, "add", "https://open.spotify.com/playlist/p1", "--name", "Inbox"]
    )
    assert result.exit_code == 0
    assert "Added" in result.output
    text = (config_dir / "watchlist.yaml").read_text()
    assert "https://open.spotify.com/playlist/p1" in text and "Inbox" in text


def test_add_is_idempotent(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    runner.invoke(app, [*flags, "add", "https://open.spotify.com/playlist/p1"])
    result = runner.invoke(app, [*flags, "add", "https://open.spotify.com/playlist/p1"])
    assert "1 source(s)" in result.output  # not duplicated


def test_add_rejects_non_playlist(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, _data, flags = env
    result = runner.invoke(app, [*flags, "add", "Bicep - Glue"])
    assert result.exit_code == 2
    assert "enqueue" in result.output
    assert not (config_dir / "watchlist.yaml").exists()


def test_status_on_empty_db(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "status"])
    assert result.exit_code == 0
    assert "status" in result.output.lower()
    assert "No sync runs yet" in result.output


def test_status_reflects_counts(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    db = _db(data_dir)
    db.upsert_track(content_hash="a", filepath="/a.flac")
    db.close()
    result = runner.invoke(app, [*flags, "status"])
    assert "downloaded" in result.output


def test_sync_empty_watchlist(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "sync"])
    assert result.exit_code == 0
    assert "empty" in result.output.lower()


def test_analyze_nothing_to_do(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "analyze"])
    assert result.exit_code == 0
    assert "Nothing to analyze" in result.output


def test_dedup_on_empty_db(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "dedup"])
    assert result.exit_code == 0
    assert "Dedup" in result.output


def test_doctor_provisions_downloader(
    env: tuple[Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import selecta.sync as sync_mod

    _config, data_dir, flags = env
    calls: list[Path] = []

    def fake_ensure(bin_dir: Path, *, release: str = "x") -> Path:
        calls.append(bin_dir)
        bin_dir.mkdir(parents=True, exist_ok=True)
        target = bin_dir / f"sockseek-{release}"
        target.write_bytes(b"BIN")
        return target

    monkeypatch.setattr(sync_mod, "ensure_sldl", fake_ensure)
    result = runner.invoke(app, [*flags, "doctor"])
    assert calls, "doctor should provision the downloader"
    assert "sockseek" in result.output


def test_doctor_download_failure_degrades_to_warning(
    env: tuple[Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import selecta.sync as sync_mod

    _config, _data, flags = env

    def fake_ensure(bin_dir: Path, *, release: str = "x") -> Path:
        raise sync_mod.SldlError("offline")

    monkeypatch.setattr(sync_mod, "ensure_sldl", fake_ensure)
    result = runner.invoke(app, [*flags, "doctor"])
    assert "Couldn't fetch sockseek" in result.output
    # doctor still renders its table and completes.
    assert "doctor" in result.output


def test_status_lists_not_downloaded_and_stale(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    db = _db(data_dir)
    db.enqueue_raw(source_channel="cli", raw_input="Obscure - Track",
                   status="failed", note="not found")
    tid = db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    pid = db.upsert_playlist("https://open.spotify.com/playlist/p", "Old Crate")
    db.add_membership(pid, tid)
    db.mark_membership_removed(pid, tid)
    db.close()
    result = runner.invoke(app, [*flags, "status"])
    assert result.exit_code == 0
    assert "Not downloaded" in result.output and "Obscure - Track" in result.output
    assert "Removed from playlist" in result.output and "Old Crate" in result.output


def test_run_chains_steps_on_empty_state(env: tuple[Path, Path, list[str]]) -> None:
    # Empty watchlist + empty DB: every step runs, none touches the network.
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "run"])
    assert result.exit_code == 0
    assert "empty" in result.output.lower()  # sync: nothing watched
    assert "Nothing to analyze" in result.output
    assert "Tag:" in result.output


def test_missing_config_is_friendly_error(tmp_path: Path) -> None:
    # No settings.yaml -> a friendly nudge to run init, not a traceback.
    flags = ["--config", str(tmp_path / "nope"), "--data", str(tmp_path / "d")]
    result = runner.invoke(app, [*flags, "tag"])
    assert result.exit_code == 2
    assert "No config found" in result.output
    assert "init" in result.output


def test_invalid_config_is_friendly_error(tmp_path: Path) -> None:
    # A present-but-broken settings.yaml reports the validation error clearly.
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.yaml").write_text(
        "analysis:\n  key_backend: banana\n", encoding="utf-8"
    )
    flags = ["--config", str(config_dir), "--data", str(tmp_path / "d")]
    result = runner.invoke(app, [*flags, "tag"])
    assert result.exit_code == 2
    assert "Configuration error" in result.output


def test_enqueue_command(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "enqueue", "Four Tet - Baby"])
    assert result.exit_code == 0
    assert "Queued" in result.output


def test_enqueue_dedup_message(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    db = _db(data_dir)
    db.upsert_track(content_hash="h", filepath="/a.flac", artist="Four Tet", title="Baby")
    db.close()
    result = runner.invoke(app, [*flags, "enqueue", "four tet - baby"])
    assert "Already have it" in result.output


def test_version_command() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert APP_NAME in result.output


def test_unwatch_removes_entry_and_marks_memberships(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, data_dir, flags = env
    url = "https://open.spotify.com/playlist/gone123"
    runner.invoke(app, [*flags, "add", url, "--name", "Bamboo"])

    db = _db(data_dir)
    pid = db.upsert_playlist(url, "Bamboo")
    tid = db.upsert_track(content_hash="h", filepath="/a.flac", artist="A", title="T")
    db.add_membership(pid, tid)
    db.close()

    result = runner.invoke(app, [*flags, "unwatch", url])
    assert result.exit_code == 0, result.output
    assert "Unwatched" in result.output and "Marked 1 track(s)" in result.output
    assert url not in (config_dir / "watchlist.yaml").read_text()

    check = _db(data_dir)
    stale = check.stale_memberships()
    assert [(name, t.id) for name, t in stale] == [("Bamboo", tid)]
    check.close()


def test_unwatch_by_name_matches_db_even_without_watchlist_entry(
    env: tuple[Path, Path, list[str]],
) -> None:
    _config, data_dir, flags = env
    db = _db(data_dir)
    pid = db.upsert_playlist("https://open.spotify.com/playlist/x", "Bamboo set ")
    tid = db.upsert_track(content_hash="h2", filepath="/b.flac", artist="A", title="T2")
    db.add_membership(pid, tid)
    db.close()

    result = runner.invoke(app, [*flags, "unwatch", "bamboo set"])
    assert result.exit_code == 0, result.output
    assert "Marked 1 track(s)" in result.output


def test_unwatch_unknown_source_exits_2(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "unwatch", "nope"])
    assert result.exit_code == 2
    assert "Unknown source" in result.output


def test_ingest_command_organises_downloaded_tracks(tmp_path: Path) -> None:
    """Resume after a download phase without touching the network.

    `ingest_tracks` was only reachable through a sync, so a run stopped
    mid-download left registered files stranded in the downloader's
    per-playlist folders with no way to lay them out.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    library = tmp_path / "lib"
    (config_dir / "settings.yaml").write_text(
        f"library:\n  path: {library}\n", encoding="utf-8"
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    stray = library / "Some Playlist" / "01 - raw.flac"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"AUDIO")

    from selecta.db import Database
    from selecta.hashing import hash_file

    with Database.open(data_dir / "pipeline.db") as db:
        db.upsert_track(
            content_hash=hash_file(stray),
            filepath=str(stray),
            artist="Bicep",
            title="Glue",
            format="flac",
        )

    result = runner.invoke(
        app, ["--config", str(config_dir), "--data", str(data_dir), "ingest"]
    )

    assert result.exit_code == 0, result.output
    assert (library / "Bicep - Glue.flac").exists()
    assert not stray.exists()
    assert not stray.parent.exists()  # emptied playlist folder cleaned up


def test_ingest_command_with_nothing_to_do(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    result = runner.invoke(
        app, ["--config", str(config_dir), "--data", str(tmp_path / "data"), "ingest"]
    )
    assert result.exit_code == 0
    assert "0" in result.output


def test_sync_source_filter_selects_one_entry(tmp_path: Path) -> None:
    """Prioritising one playlist must not re-walk every other watched source."""
    from selecta.cli import _select_entries
    from selecta.config import WatchlistEntry

    entries = [
        WatchlistEntry(source="https://open.spotify.com/playlist/AAA", name="First"),
        WatchlistEntry(source="https://open.spotify.com/playlist/BBB", name="Second"),
    ]
    by_url = _select_entries(entries, "https://open.spotify.com/playlist/BBB")
    assert [e.source for e in by_url] == ["https://open.spotify.com/playlist/BBB"]

    by_name = _select_entries(entries, "first")  # case-insensitive friendly name
    assert [e.source for e in by_name] == ["https://open.spotify.com/playlist/AAA"]


def test_sync_source_filter_unknown_raises(tmp_path: Path) -> None:
    import typer

    from selecta.cli import _select_entries
    from selecta.config import WatchlistEntry

    entries = [WatchlistEntry(source="https://open.spotify.com/playlist/AAA")]
    with pytest.raises(typer.Exit):
        _select_entries(entries, "nope")


def test_sync_source_filter_none_returns_everything(tmp_path: Path) -> None:
    from selecta.cli import _select_entries
    from selecta.config import WatchlistEntry

    entries = [WatchlistEntry(source="a.txt"), WatchlistEntry(source="b.txt")]
    assert _select_entries(entries, None) == entries
