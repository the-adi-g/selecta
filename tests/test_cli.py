"""Phase 7: CLI happy paths and --dry-run via Typer's CliRunner.

No command under test touches the network: sync is exercised only in --dry-run
(render-only) mode, and analyze avoids building the Essentia analyzer unless
there is real work and it is not a dry run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from selecta import APP_NAME
from selecta.cli import app
from selecta.config import resolve_paths
from selecta.db import Database, TrackStatus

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
    for cmd in ("sync", "analyze", "tag", "dedup", "status", "run", "add"):
        assert cmd in result.output


def test_add_writes_watchlist(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, _data, flags = env
    result = runner.invoke(app, [*flags, "add", "spotify://p1", "--crate", "inbox"])
    assert result.exit_code == 0
    assert "Added" in result.output
    text = (config_dir / "watchlist.yaml").read_text()
    assert "spotify://p1" in text and "inbox" in text


def test_add_is_idempotent(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    runner.invoke(app, [*flags, "add", "spotify://p1"])
    result = runner.invoke(app, [*flags, "add", "spotify://p1"])
    assert "1 sources watched" in result.output  # not duplicated


def test_add_dry_run_writes_nothing(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, _data, flags = env
    result = runner.invoke(app, [*flags, "--dry-run", "add", "spotify://p1"])
    assert result.exit_code == 0
    assert "would add" in result.output.lower()
    assert not (config_dir / "watchlist.yaml").exists()  # no mutation under dry-run


def test_enqueue_dry_run_inserts_nothing(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    result = runner.invoke(app, [*flags, "--dry-run", "enqueue", "Four Tet - Baby"])
    assert result.exit_code == 0
    assert "would queue" in result.output.lower()
    db = _db(data_dir)
    assert db.conn.execute("SELECT COUNT(*) FROM queue").fetchone()[0] == 0
    db.close()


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


def test_sync_dry_run_renders_without_network(env: tuple[Path, Path, list[str]]) -> None:
    config_dir, _data, flags = env
    (config_dir / "watchlist.yaml").write_text(
        "entries:\n  - source: spotify://p1\n", encoding="utf-8"
    )
    result = runner.invoke(app, [*flags, "--dry-run", "sync"])
    assert result.exit_code == 0
    assert "would run" in result.output
    assert "spotify://p1" in result.output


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


def test_analyze_dry_run_counts_without_essentia(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    db = _db(data_dir)
    db.upsert_track(content_hash="a", filepath="/a.flac")
    db.close()
    result = runner.invoke(app, [*flags, "--dry-run", "analyze"])
    assert result.exit_code == 0
    assert "would analyze 1" in result.output


def test_tag_dry_run(env: tuple[Path, Path, list[str]]) -> None:
    _config, data_dir, flags = env
    db = _db(data_dir)
    tid = db.upsert_track(content_hash="a", filepath="/a.flac")
    db.set_status(tid, TrackStatus.ANALYZED)
    db.record_analysis(tid, analyzer_version="1", bpm=128)
    db.close()
    result = runner.invoke(app, [*flags, "--dry-run", "tag"])
    assert result.exit_code == 0
    assert "would tag 1" in result.output


def test_dedup_dry_run(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "--dry-run", "dedup"])
    assert result.exit_code == 0
    assert "Dedup" in result.output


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


def test_run_dry_run_chains_steps(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "--dry-run", "run"])
    assert result.exit_code == 0
    assert "run" in result.output.lower()
    assert "would" in result.output.lower()  # dry-run plans, doesn't act


def test_listen_without_token_is_friendly(env: tuple[Path, Path, list[str]]) -> None:
    _config, _data, flags = env
    result = runner.invoke(app, [*flags, "listen"])
    assert result.exit_code == 2
    assert "TELEGRAM_BOT_TOKEN" in result.output


def test_version_command() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert APP_NAME in result.output
