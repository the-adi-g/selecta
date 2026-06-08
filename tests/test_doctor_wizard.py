"""Phase 8: environment doctor and the interactive init wizard."""

from __future__ import annotations

from pathlib import Path

from selecta.config import Settings, load_secrets, load_settings, resolve_paths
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
    results = run_checks(
        _paths(tmp_path),
        _settings(tmp_path),
        which=lambda name: f"/usr/bin/{name}",
        has_module=lambda name: True,
        env={"SLSK_USER": "dj", "SLSK_PASS": "x"},
        python_version=(3, 12),
    )
    assert all_required_ok(results)
    names = {r.name: r for r in results}
    assert names["ffmpeg"].ok and names["essentia"].ok


def test_doctor_missing_required_ffmpeg_fails(tmp_path: Path) -> None:
    results = run_checks(
        _paths(tmp_path),
        _settings(tmp_path),
        which=lambda name: None,  # nothing on PATH
        has_module=lambda name: False,
        env={},
        python_version=(3, 12),
    )
    assert not all_required_ok(results)
    ffmpeg = next(r for r in results if r.name == "ffmpeg")
    assert ffmpeg.required and not ffmpeg.ok and "ffmpeg" in ffmpeg.fix


def test_doctor_missing_optional_does_not_fail(tmp_path: Path) -> None:
    # keyfinder + essentia missing, but ffmpeg present and dirs writable.
    results = run_checks(
        _paths(tmp_path),
        _settings(tmp_path),
        which=lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None,
        has_module=lambda name: False,
        env={},
        python_version=(3, 12),
    )
    assert all_required_ok(results)  # optionals don't block
    keyfinder = next(r for r in results if r.name == "keyfinder-cli")
    assert not keyfinder.required


def test_doctor_old_python_flagged(tmp_path: Path) -> None:
    results = run_checks(
        _paths(tmp_path),
        which=lambda name: f"/usr/bin/{name}",
        has_module=lambda name: True,
        env={},
        python_version=(3, 10),
    )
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
            "Key backend": "essentia",
            "Soulseek username": "dj",
            "Run mode": "manual",
            "name_format": "{artist} - {title}",
        },
        secrets={"Soulseek password": "hunter2"},
        confirms={"Transcode": True, "Spotify": False},
    )
    settings = run_wizard(paths, io)

    assert paths.settings_file.exists()
    assert paths.watchlist_file.exists()
    assert paths.env_file.exists()

    # settings.yaml round-trips and reflects the answers.
    loaded = load_settings(paths.config_dir)
    assert loaded.library.path == Path(tmp_path / "music")
    assert loaded.analysis.key_backend == "essentia"
    assert settings.sync.preferred_format == "flac"

    # The generated file is self-documenting and points at extra sldl config.
    text = paths.settings_file.read_text()
    assert "Extra sldl configuration goes here" in text
    assert "extra_args" in text


def test_wizard_secrets_go_only_to_env_and_are_private(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    io = _scripted_io(
        answers={"Soulseek username": "dj", "Library path": str(tmp_path / "m")},
        secrets={"Soulseek password": "hunter2"},
        confirms={"Spotify": False},
    )
    run_wizard(paths, io)

    # Secret is in .env, NOT in settings.yaml.
    assert "hunter2" not in paths.settings_file.read_text()
    secrets = load_secrets(paths.env_file)
    assert secrets.slsk_user == "dj" and secrets.slsk_pass == "hunter2"
    # .env must be private (0600).
    mode = paths.env_file.stat().st_mode & 0o777
    assert mode == 0o600


def test_wizard_skips_spotify_when_declined(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    io = _scripted_io(
        answers={"Library path": str(tmp_path / "m"), "Soulseek username": ""},
        secrets={},
        confirms={"Spotify": False},
    )
    run_wizard(paths, io)
    secrets = load_secrets(paths.env_file)
    assert not secrets.spotify_client_id
