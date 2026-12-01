"""Phase 1: layered config loading, precedence, validation, and path derivation."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from selecta import APP_NAME
from selecta.config import (
    ConfigError,
    Secrets,
    default_config_dir,
    default_data_dir,
    load_secrets,
    load_settings,
    load_watchlist,
    make_private,
    resolve_paths,
)

EXAMPLES = Path(__file__).resolve().parent.parent / "config"


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """A config dir seeded with the committed example settings + watchlist."""
    shutil.copy(EXAMPLES / "settings.example.yaml", tmp_path / "settings.yaml")
    shutil.copy(EXAMPLES / "watchlist.example.yaml", tmp_path / "watchlist.yaml")
    return tmp_path


def test_example_settings_load(config_dir: Path) -> None:
    settings = load_settings(config_dir, env={})
    assert settings.library.path == Path("/data/library")
    assert settings.sync.preferred_format == "flac"
    # Defaults fill in anything the file omits.
    assert settings.schedule.interval_minutes == 360


def test_defaults_apply_when_section_absent(tmp_path: Path) -> None:
    (tmp_path / "settings.yaml").write_text("library:\n  path: /music\n", encoding="utf-8")
    settings = load_settings(tmp_path, env={})
    assert settings.sync.preferred_format == "flac"  # baked-in default
    assert settings.sync.min_bitrate_kbps == 320


def test_env_overrides_file_overrides_default(config_dir: Path) -> None:
    # File says 360; env wins.
    env = {f"{APP_NAME.upper()}_SCHEDULE__INTERVAL_MINUTES": "15"}
    settings = load_settings(config_dir, env=env)
    assert settings.schedule.interval_minutes == 15
    # And explicit overrides beat env.
    settings2 = load_settings(config_dir, env=env, overrides={"schedule": {"interval_minutes": 5}})
    assert settings2.schedule.interval_minutes == 5


def test_env_can_override_a_nested_number(config_dir: Path) -> None:
    env = {f"{APP_NAME.upper()}_SYNC__LENGTH_TOLERANCE_S": "10"}
    settings = load_settings(config_dir, env=env)
    assert settings.sync.length_tolerance_s == 10


def test_missing_required_library_path_is_clear_error(tmp_path: Path) -> None:
    # Empty library section -> the missing field is library.path specifically.
    (tmp_path / "settings.yaml").write_text("library: {}\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_settings(tmp_path, env={})
    assert "library.path" in str(exc.value)


def test_invalid_enum_is_clear_error(tmp_path: Path) -> None:
    (tmp_path / "settings.yaml").write_text(
        "library:\n  path: /m\nschedule:\n  mode: banana\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError) as exc:
        load_settings(tmp_path, env={})
    assert "schedule.mode" in str(exc.value)


def test_unknown_key_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "settings.yaml").write_text(
        "library:\n  path: /m\n  typoed_field: 1\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        load_settings(tmp_path, env={})


def test_malformed_yaml_is_clear_error(tmp_path: Path) -> None:
    (tmp_path / "settings.yaml").write_text("library: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_settings(tmp_path, env={})
    assert "valid YAML" in str(exc.value)


def test_library_path_strips_stray_whitespace() -> None:
    from selecta.config import Settings

    settings = Settings.model_validate({"library": {"path": "/music/lib "}})
    assert settings.library.path == Path("/music/lib")


def test_watchlist_loads_entries(config_dir: Path) -> None:
    wl = load_watchlist(config_dir)
    assert len(wl.entries) == 1
    assert wl.entries[0].name == "Inbox"
    assert wl.entries[0].name == "Inbox"


def test_watchlist_empty_when_absent(tmp_path: Path) -> None:
    assert load_watchlist(tmp_path).entries == []


def test_secrets_load_from_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SLSK_USER=dj\nSLSK_PASS=hunter2\n", encoding="utf-8")
    secrets = load_secrets(env_file)
    assert secrets.slsk_user == "dj"
    assert secrets.slsk_pass == "hunter2"
    assert secrets.spotify_client_id is None


def test_secrets_default_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SLSK_USER", "SLSK_PASS", "SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)
    assert load_secrets(None) == Secrets()


def test_paths_derive_from_app_name() -> None:
    paths = resolve_paths()
    # The app name must appear in both dirs — nothing hardcoded elsewhere.
    assert APP_NAME in paths.config_dir.parts
    assert APP_NAME in paths.data_dir.parts
    assert paths.db_path.name == "pipeline.db"
    assert paths.settings_file.name == "settings.yaml"


def test_paths_explicit_override(tmp_path: Path) -> None:
    paths = resolve_paths(config_dir=tmp_path / "c", data_dir=tmp_path / "d")
    assert paths.config_dir == tmp_path / "c"
    assert paths.db_path == tmp_path / "d" / "pipeline.db"


def test_paths_env_redirect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(f"{APP_NAME.upper()}_CONFIG_DIR", str(tmp_path / "envcfg"))
    paths = resolve_paths()
    assert paths.config_dir == tmp_path / "envcfg"


@pytest.mark.parametrize("kbps", [256, 0])
def test_the_bitrate_floor_cannot_go_below_320(tmp_path: Path, kbps: int) -> None:
    (tmp_path / "settings.yaml").write_text(
        f"library:\n  path: /m\nsync:\n  min_bitrate_kbps: {kbps}\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="min_bitrate_kbps"):
        load_settings(tmp_path, env={})


def test_only_flac_and_mp3_are_accepted_formats(tmp_path: Path) -> None:
    (tmp_path / "settings.yaml").write_text(
        "library:\n  path: /m\nsync:\n  preferred_format: m4a\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="preferred_format"):
        load_settings(tmp_path, env={})


def test_windows_dirs_use_appdata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert default_config_dir() == tmp_path / "Roaming" / APP_NAME
    assert default_data_dir() == tmp_path / "Local" / APP_NAME


def test_make_private_restricts_mode(tmp_path: Path) -> None:
    p = tmp_path / "f"
    p.write_text("x")
    make_private(p)
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_make_private_raises_on_posix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(path: object, mode: int) -> None:
        raise PermissionError("nope")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "chmod", boom)
    with pytest.raises(OSError):
        make_private(tmp_path)


def test_make_private_ignores_failure_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def boom(path: object, mode: int) -> None:
        raise PermissionError("nope")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "chmod", boom)
    make_private(tmp_path)
