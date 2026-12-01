"""Setup endpoints and the background Spotify login."""

from __future__ import annotations

import json
import threading
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeSpotify, track
from selecta import APP_NAME
from selecta.config import AppPaths, Secrets, load_secrets
from selecta.spotify import Playlist
from selecta.spotify_auth import REDIRECT_URI, AuthError, run_auth_flow
from selecta.web.server import WebApp

TOKEN = "test-token"
URL = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
BUSY = f"Another Spotify login is still waiting. Close other {APP_NAME} windows and try again."


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WebApp:
    for key in (
        "SLSK_USER",
        "SLSK_PASS",
        "SPOTIFY_CLIENT_ID",
        "SPOTIFY_CLIENT_SECRET",
        "SPOTIFY_REFRESH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    playlist = Playlist(name="Bangers", tracks=[track(f"t{i}") for i in range(3)])
    spotify = FakeSpotify(playlists={URL: playlist})
    return WebApp(
        paths=AppPaths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data"),
        token=TOKEN,
        port=8765,
        spotify=lambda _secrets: spotify,
        setup_post=lambda *_a: 200,
    )


def _call(
    app: WebApp, method: str, path: str, payload: Any = None, *, token: str | None = TOKEN
) -> tuple[int, Any]:
    headers = {"Host": "127.0.0.1:8765"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body = b"" if payload is None else json.dumps(payload).encode()
    status, _hdrs, raw = app.handle(method, path, headers, body)
    return status, json.loads(raw)


def _with_spotify_app(app: WebApp) -> None:
    assert (
        _call(app, "POST", "/api/setup/spotify-app", {"client_id": "id", "client_secret": "s"})[0]
        == 200
    )


def test_setup_post_without_a_token_is_rejected(app: WebApp, tmp_path: Path) -> None:
    status, payload = _call(
        app, "POST", "/api/setup/folder", {"path": str(tmp_path / "lib")}, token=None
    )
    assert status == 403  # the existing token check, shared by every write
    assert "error" in payload
    assert not app.paths.settings_file.exists()


def test_setup_post_from_a_foreign_origin_is_rejected(app: WebApp, tmp_path: Path) -> None:
    status, _hdrs, _raw = app.handle(
        "POST",
        "/api/setup/folder",
        {
            "Host": "127.0.0.1:8765",
            "Authorization": f"Bearer {TOKEN}",
            "Origin": "http://evil.example",
        },
        json.dumps({"path": str(tmp_path / "lib")}).encode(),
    )
    assert status == 403
    assert not app.paths.settings_file.exists()


def test_get_setup_describes_the_first_step(app: WebApp) -> None:
    status, payload = _call(app, "GET", "/api/setup", token=None)
    assert status == 200
    assert payload["step"] == "folder" and payload["configured"] is False
    assert payload["redirect_uri"] == REDIRECT_URI
    assert payload["app_name"] == APP_NAME
    assert payload["default_library"].endswith(APP_NAME)


def test_full_setup_walkthrough(app: WebApp, tmp_path: Path) -> None:
    def waiter(expected_state: str) -> tuple[str, str]:
        return "c0de", expected_state

    app.auth_flow = partial(
        run_auth_flow,
        code_waiter=waiter,
        exchanger=lambda _code, _secrets: {"refresh_token": "rt-1", "scope": ""},
    )

    status, payload = _call(app, "POST", "/api/setup/folder", {"path": str(tmp_path / "lib")})
    assert status == 200, payload

    status, payload = _call(app, "POST", "/api/setup/soulseek", {"generate": True})
    assert status == 200, payload
    assert payload["user"].startswith(APP_NAME)
    assert "password" not in payload  # the secret stays in .env

    _with_spotify_app(app)

    status, payload = _call(app, "POST", "/api/setup/spotify-login")
    assert status == 200, payload
    assert payload["authorize_url"].startswith("https://accounts.spotify.com/authorize?")
    assert app.spotify_login.wait(timeout=5)
    status, payload = _call(app, "GET", "/api/setup/spotify-login", token=None)
    assert payload["state"] == "ok", payload
    assert load_secrets(app.paths.env_file).spotify_refresh_token == "rt-1"

    status, payload = _call(app, "POST", "/api/setup/playlist", {"url": URL})
    assert status == 200, payload
    assert payload == {"tracks": 3}

    status, payload = _call(app, "GET", "/api/setup", token=None)
    assert payload["configured"] is True and payload["step"] == "done"
    assert payload["playlists"] == 1


def test_soulseek_with_own_account(app: WebApp) -> None:
    status, payload = _call(app, "POST", "/api/setup/soulseek", {"user": "me", "password": "pw"})
    assert status == 200 and payload == {"user": "me"}
    secrets = load_secrets(app.paths.env_file)
    assert (secrets.slsk_user, secrets.slsk_pass) == ("me", "pw")


def test_a_bad_spotify_app_is_a_400_with_plain_copy(app: WebApp) -> None:
    app.setup_post = lambda *_a: 400
    status, payload = _call(
        app, "POST", "/api/setup/spotify-app", {"client_id": "id", "client_secret": "nope"}
    )
    assert status == 400
    assert "don't work together" in payload["error"]
    assert not app.paths.env_file.exists()


def test_an_empty_folder_is_refused(app: WebApp) -> None:
    status, payload = _call(app, "POST", "/api/setup/folder", {"path": "  "})
    assert status == 400 and payload["error"]
    assert not app.paths.settings_file.exists()


def test_a_bad_playlist_link_is_a_400(app: WebApp) -> None:
    status, payload = _call(app, "POST", "/api/setup/playlist", {"url": "not a link"})
    assert status == 400 and "playlist link" in payload["error"]


def test_a_non_object_body_is_a_400(app: WebApp) -> None:
    status, payload = _call(app, "POST", "/api/setup/folder", ["nope"])
    assert status == 400 and payload["error"]


def test_unknown_setup_route_is_404(app: WebApp) -> None:
    assert _call(app, "POST", "/api/setup/nope", {})[0] == 404
    assert _call(app, "GET", "/api/setup/nope", token=None)[0] == 404


def test_login_needs_the_spotify_app_first(app: WebApp) -> None:
    calls: list[object] = []
    app.auth_flow = lambda *a, **k: calls.append(a) or ("x", "")
    status, payload = _call(app, "POST", "/api/setup/spotify-login")
    assert status == 400 and "Client ID" in payload["error"]
    assert calls == []


def test_login_state_starts_idle(app: WebApp) -> None:
    status, payload = _call(app, "GET", "/api/setup/spotify-login", token=None)
    assert status == 200 and payload == {"state": "idle", "message": ""}


def test_second_login_while_waiting_reuses_the_first(app: WebApp) -> None:
    _with_spotify_app(app)
    release = threading.Event()
    listeners: list[str] = []

    def waiter(expected_state: str) -> tuple[str, str]:
        listeners.append(expected_state)
        assert release.wait(timeout=5)
        return "c0de", expected_state

    app.auth_flow = partial(
        run_auth_flow,
        code_waiter=waiter,
        exchanger=lambda _code, _secrets: {"refresh_token": "rt-2"},
    )
    first = _call(app, "POST", "/api/setup/spotify-login")
    assert _call(app, "GET", "/api/setup/spotify-login", token=None)[1]["state"] == "waiting"
    second = _call(app, "POST", "/api/setup/spotify-login")
    assert first == second
    assert first[0] == 200

    release.set()
    assert app.spotify_login.wait(timeout=5)
    assert len(listeners) == 1  # one loopback listener, not two
    assert app.spotify_login.state()["state"] == "ok"
    assert load_secrets(app.paths.env_file).spotify_refresh_token == "rt-2"


@pytest.mark.parametrize(
    "failure",
    [
        OSError(48, "Address already in use"),
        AuthError("Port 48721 is busy"),  # what the real waiter raises, chained below
    ],
)
def test_a_busy_callback_port_ends_in_error(app: WebApp, failure: Exception) -> None:
    _with_spotify_app(app)
    if isinstance(failure, AuthError):
        failure.__cause__ = OSError(48, "Address already in use")

    def waiter(_expected: str) -> tuple[str, str]:
        raise failure

    app.auth_flow = partial(run_auth_flow, code_waiter=waiter)
    status, payload = _call(app, "POST", "/api/setup/spotify-login")
    assert status == 200 and payload["authorize_url"]  # the URL arrived before the failure
    assert app.spotify_login.wait(timeout=5)
    assert app.spotify_login.state() == {"state": "error", "message": BUSY}
    assert load_secrets(app.paths.env_file).spotify_refresh_token is None


def test_an_auth_error_is_explained(app: WebApp) -> None:
    _with_spotify_app(app)

    def waiter(_expected: str) -> tuple[str, str]:
        raise AuthError("INVALID_CLIENT: Invalid redirect URI")

    app.auth_flow = partial(run_auth_flow, code_waiter=waiter)
    _call(app, "POST", "/api/setup/spotify-login")
    assert app.spotify_login.wait(timeout=5)
    state = app.spotify_login.state()
    assert state["state"] == "error" and REDIRECT_URI in state["message"]


def test_a_failure_before_the_url_answers_at_once(app: WebApp) -> None:
    _with_spotify_app(app)

    def broken(_secrets: Secrets, **_kwargs: Any) -> tuple[str, str]:
        raise AuthError("Spotify said: user not registered")

    app.auth_flow = broken
    status, payload = _call(app, "POST", "/api/setup/spotify-login")
    assert status == 400 and "User Management" in payload["error"]
    assert app.spotify_login.state()["state"] == "error"


def test_a_login_can_be_retried_after_an_error(app: WebApp) -> None:
    _with_spotify_app(app)

    def busy(_expected: str) -> tuple[str, str]:
        raise OSError(48, "Address already in use")

    app.auth_flow = partial(run_auth_flow, code_waiter=busy)
    _call(app, "POST", "/api/setup/spotify-login")
    assert app.spotify_login.wait(timeout=5)

    app.auth_flow = partial(
        run_auth_flow,
        code_waiter=lambda expected: ("c0de", expected),
        exchanger=lambda _code, _secrets: {"refresh_token": "rt-3"},
    )
    assert _call(app, "POST", "/api/setup/spotify-login")[0] == 200
    assert app.spotify_login.wait(timeout=5)
    assert app.spotify_login.state()["state"] == "ok"


def test_a_new_spotify_app_asks_for_a_new_login(app: WebApp) -> None:
    _with_spotify_app(app)
    from selecta.wizard import write_env

    write_env(app.paths.env_file, {"SPOTIFY_REFRESH_TOKEN": "old"})
    same = {"client_id": "id", "client_secret": "s2"}
    assert _call(app, "POST", "/api/setup/spotify-app", same) == (
        200, {"ok": True, "login_required": False}
    )
    other = {"client_id": "other-id", "client_secret": "s"}
    assert _call(app, "POST", "/api/setup/spotify-app", other) == (
        200, {"ok": True, "login_required": True}
    )
    assert load_secrets(app.paths.env_file).spotify_refresh_token is None


def test_a_login_waiting_for_the_old_app_is_not_rejoined_or_saved(app: WebApp) -> None:
    _with_spotify_app(app)
    releases = [threading.Event(), threading.Event()]
    listeners: list[str] = []

    def waiter(expected_state: str) -> tuple[str, str]:
        listeners.append(expected_state)
        assert releases[len(listeners) - 1].wait(timeout=5)
        return "c0de", expected_state

    app.auth_flow = partial(
        run_auth_flow,
        code_waiter=waiter,
        exchanger=lambda _code, secrets: {"refresh_token": f"rt-{secrets.spotify_client_id}"},
    )
    first = _call(app, "POST", "/api/setup/spotify-login")
    old_attempt = app.spotify_login._attempt
    assert old_attempt is not None

    new_app = {"client_id": "new-id", "client_secret": "s"}
    assert _call(app, "POST", "/api/setup/spotify-app", new_app)[0] == 200
    assert _call(app, "GET", "/api/setup/spotify-login", token=None)[1]["state"] == "idle"

    second = _call(app, "POST", "/api/setup/spotify-login")
    assert second[0] == 200 and second != first  # a fresh attempt, for the new app
    assert len(listeners) == 2

    releases[1].set()
    assert app.spotify_login.wait(timeout=5)
    releases[0].set()  # the old login finishes late
    assert old_attempt.done.wait(timeout=5)
    assert load_secrets(app.paths.env_file).spotify_refresh_token == "rt-new-id"
    assert app.spotify_login.state()["state"] == "ok"


def test_resaving_the_same_spotify_app_keeps_a_waiting_login(app: WebApp) -> None:
    """The commonest mistake: Spotify says "Invalid redirect URI", the user goes
    Back and saves the same app again. The waiting login (and its listener on
    the callback port) must be rejoined, not orphaned."""
    _with_spotify_app(app)
    release = threading.Event()
    listeners: list[str] = []

    def waiter(expected_state: str) -> tuple[str, str]:
        listeners.append(expected_state)
        assert release.wait(timeout=5)
        return "c0de", expected_state

    app.auth_flow = partial(
        run_auth_flow,
        code_waiter=waiter,
        exchanger=lambda _code, _secrets: {"refresh_token": "rt-same"},
    )
    first = _call(app, "POST", "/api/setup/spotify-login")
    same_app = {"client_id": "id", "client_secret": "s"}
    assert _call(app, "POST", "/api/setup/spotify-app", same_app) == (
        200, {"ok": True, "login_required": True}
    )
    assert _call(app, "GET", "/api/setup/spotify-login", token=None)[1]["state"] == "waiting"
    assert _call(app, "POST", "/api/setup/spotify-login") == first
    assert len(listeners) == 1

    release.set()
    assert app.spotify_login.wait(timeout=5)
    assert load_secrets(app.paths.env_file).spotify_refresh_token == "rt-same"
