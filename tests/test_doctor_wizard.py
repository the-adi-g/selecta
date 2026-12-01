"""Phase 8: environment doctor and the interactive init wizard."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from selecta.config import (
    AppPaths,
    Secrets,
    Settings,
    load_secrets,
    load_settings,
    resolve_paths,
)
from selecta.doctor import all_required_ok, run_checks
from selecta.wizard import WizardIO, run_wizard


def _paths(tmp_path: Path):
    return resolve_paths(config_dir=tmp_path / "config", data_dir=tmp_path / "data")


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_validate({"library": {"path": str(tmp_path / "lib")}})


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #


def test_doctor_all_present(tmp_path: Path) -> None:
    secrets = Secrets(
        slsk_user="dj", slsk_pass="x", spotify_client_id="id",
        spotify_client_secret="s", spotify_refresh_token="rt",
    )
    results = run_checks(_paths(tmp_path), _settings(tmp_path), secrets=secrets,
                         python_version=(3, 12))
    assert all_required_ok(results)
    assert {r.name for r in results if not r.ok} == {"sockseek binary"}  # not fetched here


def test_missing_credentials_are_reported_but_not_blocking(tmp_path: Path) -> None:
    results = run_checks(_paths(tmp_path), _settings(tmp_path), secrets=Secrets(),
                         python_version=(3, 12))
    assert all_required_ok(results)
    by_name = {r.name: r for r in results}
    for name in ("soulseek creds", "spotify app", "spotify login"):
        assert not by_name[name].ok and not by_name[name].required
    assert "spotify-auth" in by_name["spotify login"].fix


def test_doctor_old_python_flagged(tmp_path: Path) -> None:
    results = run_checks(_paths(tmp_path), secrets=Secrets(), python_version=(3, 10))
    py = next(r for r in results if r.name.startswith("python"))
    assert not py.ok and py.required


# --------------------------------------------------------------------------- #
# wizard
# --------------------------------------------------------------------------- #


def _scripted_io(answers: dict[str, str], secrets: dict[str, str], confirms: dict[str, bool]):
    def ask(prompt: str, default: str) -> str:
        for key, val in answers.items():
            if key in prompt:
                return val
        return default

    def ask_secret(prompt: str) -> str:
        for key, val in secrets.items():
            if key in prompt:
                return val
        return ""

    def confirm(prompt: str, default: bool) -> bool:
        for key, val in confirms.items():
            if key in prompt:
                return val
        return default

    return WizardIO(ask=ask, ask_secret=ask_secret, confirm=confirm)


def test_wizard_writes_all_three_files(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    io = _scripted_io(
        answers={
            "Library path": str(tmp_path / "music"),
            "Preferred format": "flac",
            "Soulseek username": "dj",
            "Run mode": "manual",
            "name_format": "{artist} - {title}",
        },
        secrets={"Soulseek password": "hunter2"},
        confirms={},
    )
    settings = run_wizard(paths, io)

    assert paths.settings_file.exists()
    assert paths.watchlist_file.exists()
    assert paths.env_file.exists()

    # settings.yaml round-trips and reflects the answers.
    loaded = load_settings(paths.config_dir)
    assert loaded.library.path == Path(tmp_path / "music")
    assert settings.sync.preferred_format == "flac"

    # The generated file is self-documenting and points at extra sockseek config.
    text = paths.settings_file.read_text(encoding="utf-8")
    assert "Extra sockseek configuration goes here" in text
    assert "extra_args" in text


def test_wizard_secrets_go_only_to_env_and_are_private(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    io = _scripted_io(
        answers={"Soulseek username": "dj", "Library path": str(tmp_path / "m")},
        secrets={"Soulseek password": "hunter2"},
        confirms={},
    )
    run_wizard(paths, io)

    # Secret is in .env, NOT in settings.yaml.
    assert "hunter2" not in paths.settings_file.read_text(encoding="utf-8")
    secrets = load_secrets(paths.env_file)
    assert secrets.slsk_user == "dj" and secrets.slsk_pass == "hunter2"
    # .env must be private (0600).
    if os.name == "posix":
        assert paths.env_file.stat().st_mode & 0o777 == 0o600


def test_wizard_skips_spotify_when_declined(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    io = _scripted_io(
        answers={"Library path": str(tmp_path / "m"), "Soulseek username": ""},
        secrets={},
        confirms={},
    )
    run_wizard(paths, io)
    secrets = load_secrets(paths.env_file)
    assert not secrets.spotify_client_id


# --------------------------------------------------------------------------- #
# env merging (injected fakes — never touches the host)
# --------------------------------------------------------------------------- #


def test_wizard_env_merge_preserves_unmanaged_keys(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.env_file.write_text(
        "SLSK_USER=olduser\nSLSK_PASS=oldpass\nSPOTIFY_REFRESH_TOKEN=keepme\n"
    )
    io = _scripted_io(
        answers={"Library path": str(tmp_path / "m"), "Soulseek username": "newuser"},
        secrets={"Soulseek password": "newpass"},
        confirms={},
    )
    run_wizard(paths, io)
    text = paths.env_file.read_text(encoding="utf-8")
    assert "SPOTIFY_REFRESH_TOKEN=keepme" in text  # unmanaged key survives
    assert "SLSK_USER=newuser" in text  # answered value wins
    # Spotify declined -> blank answers must not clobber (no existing value here, so blank ok)
    assert "SLSK_PASS=newpass" in text


# --------------------------------------------------------------------------- #
# Generated files survive awkward user input
# --------------------------------------------------------------------------- #


def test_generated_settings_parse_with_a_quote_bearing_library_path(
    tmp_path: Path,
) -> None:
    """The template is hand-written for its comments, so values must be escaped."""
    paths = AppPaths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data")
    awkward = str(tmp_path / 'My "Best" Music: vol 1')
    io = _scripted_io({"Library path": awkward}, {}, {})
    run_wizard(paths, io)

    # It must not merely be written — it must load back as the same path.
    reloaded = load_settings(paths.config_dir)
    assert str(reloaded.library.path) == awkward


def test_generated_settings_survive_a_colon_in_the_name_format(tmp_path: Path) -> None:
    paths = AppPaths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data")
    io = _scripted_io({"Filename layout": "{artist}: {title}"}, {}, {})
    run_wizard(paths, io)
    assert load_settings(paths.config_dir).library.name_format == "{artist}: {title}"


@pytest.mark.parametrize(
    "secret",
    [
        "p@ss word",
        "pass#word",           # '#' would start a comment
        'quote"inside',
        "  padded  ",          # surrounding spaces would be eaten
        "back\\slash",
    ],
)
def test_env_round_trips_awkward_secrets(tmp_path: Path, secret: str) -> None:
    from selecta.wizard import _read_env, write_env

    env = tmp_path / ".env"
    write_env(env, {"SLSK_PASS": secret})
    assert _read_env(env)["SLSK_PASS"] == secret


def test_env_preserves_keys_the_wizard_does_not_manage(tmp_path: Path) -> None:
    from selecta.wizard import _read_env, write_env

    env = tmp_path / ".env"
    write_env(env, {"SPOTIFY_REFRESH_TOKEN": "tok en#1"})
    write_env(env, {"SLSK_USER": "dj", "SLSK_PASS": ""})
    values = _read_env(env)
    assert values["SPOTIFY_REFRESH_TOKEN"] == "tok en#1"
    assert values["SLSK_USER"] == "dj"


def test_removing_env_keys_keeps_the_rest(tmp_path: Path) -> None:
    from selecta.wizard import _read_env, remove_env_keys, write_env

    env = tmp_path / ".env"
    remove_env_keys(env, ["SPOTIFY_REFRESH_TOKEN"])  # nothing to remove: no file appears
    assert not env.exists()
    write_env(env, {"SLSK_PASS": "p#ss word", "SPOTIFY_REFRESH_TOKEN": "tok"})
    remove_env_keys(env, iter(["SPOTIFY_REFRESH_TOKEN", "NOT_THERE"]))
    assert _read_env(env) == {"SLSK_PASS": "p#ss word"}
    if os.name == "posix":
        assert env.stat().st_mode & 0o077 == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_env_is_owner_readable_only(tmp_path: Path) -> None:
    from selecta.wizard import write_env

    env = tmp_path / ".env"
    write_env(env, {"SLSK_PASS": "secret"})
    assert env.stat().st_mode & 0o077 == 0


# --------------------------------------------------------------------------- #
# Invalid choices re-prompt instead of exploding at the end
# --------------------------------------------------------------------------- #


def test_wizard_reprompts_on_an_invalid_choice(tmp_path: Path) -> None:
    """A typo used to reach pydantic and surface as a traceback, losing the run."""
    paths = AppPaths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data")
    formats = iter(["falc", "mp3"])  # typo, then a real answer
    said: list[str] = []

    def ask(prompt: str, default: str) -> str:
        if prompt.startswith("Preferred format"):
            return next(formats)
        if prompt.startswith("Library path"):
            return str(tmp_path / "lib")
        return default

    io = WizardIO(
        ask=ask,
        ask_secret=lambda _p: "",
        confirm=lambda _p, default: default,
        say=said.append,
    )
    settings = run_wizard(paths, io)

    assert settings.sync.preferred_format == "mp3"
    assert any("isn't one of" in message for message in said)
