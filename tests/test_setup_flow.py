"""The logic behind the browser setup flow."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from conftest import FakeSpotify, track
from selecta import APP_NAME
from selecta.config import AppPaths, load_secrets, load_settings
from selecta.db import Database
from selecta.setup_flow import (
    SetupError,
    add_playlist,
    explain_spotify_error,
    generate_soulseek_credentials,
    save_library,
    save_soulseek,
    save_spotify_app,
    setup_status,
    verify_spotify_app,
)
from selecta.spotify import Playlist
from selecta.wizard import write_env

URL = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppPaths:
    for key in (
        "SLSK_USER",
        "SLSK_PASS",
        "SPOTIFY_CLIENT_ID",
        "SPOTIFY_CLIENT_SECRET",
        "SPOTIFY_REFRESH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    return AppPaths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data")


def _spotify(n: int = 3) -> FakeSpotify:
    playlist = Playlist(name="Bangers", tracks=[track(f"t{i}") for i in range(n)])
    return FakeSpotify(playlists={URL: playlist})


def test_status_walks_the_steps_in_order(paths: AppPaths, tmp_path: Path) -> None:
    assert setup_status(paths).step == "folder"
    save_library(paths, tmp_path / "lib")
    assert setup_status(paths).step == "soulseek"
    save_soulseek(paths, "me", "pw")
    assert setup_status(paths).step == "spotify_app"
    save_spotify_app(paths, "id", "secret", post=lambda *a: 200)
    assert setup_status(paths).step == "spotify_login"
    write_env(paths.env_file, {"SPOTIFY_REFRESH_TOKEN": "tok"})
    assert setup_status(paths).step == "playlist"
    add_playlist(paths, URL, _spotify())
    status = setup_status(paths)
    assert status.step == "done" and status.configured
    assert status.soulseek_user == "me" and status.playlists == 1


@pytest.mark.parametrize("typed", ["Music", "my music/dj", "./lib", ""])
def test_a_relative_folder_is_refused(paths: AppPaths, typed: str) -> None:
    """A relative path would land the library inside the unzipped app folder."""
    from selecta.setup_flow import default_library_dir

    with pytest.raises(SetupError) as info:
        save_library(paths, Path(typed))
    assert str(info.value) == (
        f"Type the full folder path, for example {default_library_dir()}."
    )
    assert not paths.settings_file.exists()


def test_a_home_relative_folder_is_expanded(
    paths: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    save_library(paths, Path("~") / "Music" / "mine")
    assert setup_status(paths).library_path == str(tmp_path / "home" / "Music" / "mine")


def test_save_library_keeps_other_settings(paths: AppPaths, tmp_path: Path) -> None:
    save_library(paths, tmp_path / "a")
    text = paths.settings_file.read_text(encoding="utf-8")
    paths.settings_file.write_text(text.replace("mode: manual", "mode: timer"), encoding="utf-8")
    save_library(paths, tmp_path / "b")
    assert "mode: timer" in paths.settings_file.read_text(encoding="utf-8")
    assert paths.watchlist_file.exists()


def test_resaving_folder_keeps_pinned_release_and_extra_args(
    paths: AppPaths, tmp_path: Path
) -> None:
    save_library(paths, tmp_path / "a")
    text = paths.settings_file.read_text(encoding="utf-8")
    text = text.replace("sldl_release: null", "sldl_release: v9.9.9").replace(
        "extra_args: []", 'extra_args: ["--desperate"]'
    )
    paths.settings_file.write_text(text, encoding="utf-8")
    save_library(paths, tmp_path / "b")
    sync = load_settings(paths.config_dir, env={}).sync
    assert sync.sldl_release == "v9.9.9" and sync.extra_args == ["--desperate"]


def test_damaged_settings_file_is_not_overwritten(paths: AppPaths, tmp_path: Path) -> None:
    paths.config_dir.mkdir(parents=True)
    paths.settings_file.write_text("library: [oops\n", encoding="utf-8")
    with pytest.raises(SetupError, match="settings file is damaged"):
        save_library(paths, tmp_path / "lib")
    assert paths.settings_file.read_text(encoding="utf-8") == "library: [oops\n"


def test_malformed_watchlist_does_not_break_status(paths: AppPaths) -> None:
    paths.config_dir.mkdir(parents=True)
    paths.watchlist_file.write_text("entries: [oops\n", encoding="utf-8")
    assert setup_status(paths).playlists == 0


def test_rate_limited_spotify_says_wait() -> None:
    with pytest.raises(SetupError, match="busy right now"):
        verify_spotify_app("id", "s", post=lambda *a: 429)


def test_folder_is_locked_once_files_exist(paths: AppPaths, tmp_path: Path) -> None:
    save_library(paths, tmp_path / "lib")
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database.open(paths.db_path)
    tid = db.add_wanted(track("Glue"))
    db.mark_ready(tid, filepath=str(tmp_path / "lib" / "a.flac"), content_hash="h")
    db.close()
    assert setup_status(paths).library_locked
    with pytest.raises(SetupError, match="Moving your library isn't supported yet."):
        save_library(paths, tmp_path / "other")
    save_library(paths, tmp_path / "lib")  # re-saving the same folder is fine
    save_library(paths, tmp_path / "x" / ".." / "lib")  # same folder, spelled differently


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions and a non-root user",
)
def test_unwritable_folder_is_rejected(paths: AppPaths, tmp_path: Path) -> None:
    locked = tmp_path / "ro"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        with pytest.raises(SetupError) as err:
            save_library(paths, locked)
        assert str(err.value) == f"{APP_NAME} can't write to that folder. Pick another one."
    finally:
        locked.chmod(0o700)


def test_generated_soulseek_credentials() -> None:
    user, pw = generate_soulseek_credentials()
    assert user.startswith(f"{APP_NAME}-") and len(user) <= 30 and len(pw) >= 20
    assert generate_soulseek_credentials()[0] != user


def test_pasted_values_are_stripped(paths: AppPaths) -> None:
    save_spotify_app(paths, " id\n", "secret \n", post=lambda *a: 200)
    secrets = load_secrets(paths.env_file)
    assert secrets.spotify_client_secret == "secret" and secrets.spotify_client_id == "id"


def _logged_in(paths: AppPaths, tmp_path: Path, client_id: str) -> None:
    save_library(paths, tmp_path / "lib")
    save_soulseek(paths, "me", "pw")
    save_spotify_app(paths, client_id, "secret", post=lambda *a: 200)
    write_env(paths.env_file, {"SPOTIFY_REFRESH_TOKEN": "tok"})
    assert setup_status(paths).step == "playlist"


def test_a_new_spotify_app_needs_a_new_login(paths: AppPaths, tmp_path: Path) -> None:
    """The old login belongs to the old app: keeping it would let the user skip
    logging in, and every later Spotify call would fail."""
    _logged_in(paths, tmp_path, "old-id")
    assert save_spotify_app(paths, "new-id", "secret2", post=lambda *a: 200) is True
    secrets = load_secrets(paths.env_file)
    assert secrets.spotify_client_id == "new-id"
    assert secrets.spotify_refresh_token is None
    assert "SPOTIFY_REFRESH_TOKEN" not in paths.env_file.read_text(encoding="utf-8")
    assert secrets.slsk_user == "me"  # nothing else is touched
    assert setup_status(paths).step == "spotify_login"
    if os.name == "posix":
        assert paths.env_file.stat().st_mode & 0o077 == 0


def test_resaving_the_same_spotify_app_keeps_the_login(paths: AppPaths, tmp_path: Path) -> None:
    _logged_in(paths, tmp_path, "same-id")
    assert save_spotify_app(paths, " same-id ", "secret2", post=lambda *a: 200) is False
    assert load_secrets(paths.env_file).spotify_refresh_token == "tok"
    assert setup_status(paths).step == "playlist"


def test_the_first_spotify_app_needs_a_login(paths: AppPaths) -> None:
    assert save_spotify_app(paths, "id", "secret", post=lambda *a: 200) is True


def test_bad_spotify_app_is_not_saved(paths: AppPaths) -> None:
    with pytest.raises(SetupError, match="don't work together"):
        save_spotify_app(paths, "id", "bad", post=lambda *a: 400)
    assert not paths.env_file.exists()


def test_bad_spotify_app_says_what_to_do() -> None:
    with pytest.raises(SetupError, match="don't work together"):
        verify_spotify_app("id", "bad", post=lambda *a: 400)


def test_spotify_unreachable_is_plain() -> None:
    def boom(*a: object) -> int:
        raise OSError("dns")

    with pytest.raises(SetupError, match="Couldn't reach Spotify"):
        verify_spotify_app("id", "s", post=boom)


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ("INVALID_CLIENT: Invalid redirect URI", "http://127.0.0.1:48721/callback"),
        ("User not registered in the Developer Dashboard", "User Management"),
        ("Premium required", "Premium"),
        ("something odd", "Spotify login didn't finish: something odd"),
    ],
)
def test_known_spotify_errors_get_a_fix(raw: str, needle: str) -> None:
    assert needle in explain_spotify_error(raw)


def test_playlist_url_with_tracking_params_is_accepted(paths: AppPaths) -> None:
    n = add_playlist(paths, f" {URL}?si=abc \n", _spotify())
    assert n == 3 and setup_status(paths).playlists == 1


def test_playlist_errors_are_plain(paths: AppPaths) -> None:
    with pytest.raises(SetupError, match="Couldn't read that playlist"):
        add_playlist(paths, URL, FakeSpotify())
    with pytest.raises(SetupError, match="playlist link"):
        add_playlist(paths, "not a link", FakeSpotify())
    assert setup_status(paths).playlists == 0
