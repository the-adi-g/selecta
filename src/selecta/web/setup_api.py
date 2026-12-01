# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTP routes behind the browser setup page, plus the background Spotify login.

Thin, like the rest of the web layer: every decision lives in
:mod:`selecta.setup_flow`. A :class:`~selecta.setup_flow.SetupError` becomes a
``400`` whose message the page shows as-is.
"""

from __future__ import annotations

import errno
import json
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from selecta import APP_NAME
from selecta.config import Secrets, load_secrets
from selecta.setup_flow import (
    SetupError,
    add_playlist,
    default_library_dir,
    explain_spotify_error,
    generate_soulseek_credentials,
    save_library,
    save_soulseek,
    setup_status,
    store_spotify_app,
    verify_spotify_app,
)
from selecta.spotify import SpotifyError
from selecta.spotify_auth import REDIRECT_URI
from selecta.wizard import write_env

if TYPE_CHECKING:
    from selecta.web.server import Response, WebApp

__all__ = ["SpotifyLogin", "handle_setup"]

LoginState = Literal["idle", "waiting", "ok", "error"]

_JSON = {"Content-Type": "application/json; charset=utf-8"}
# How long a POST waits for the authorize URL. The real flow builds it before
# any I/O, so this only bounds a broken flow; the request never hangs.
_URL_TIMEOUT_SECONDS = 5.0
# EADDRINUSE differs per OS (macOS 48, Linux 98, Windows 10048); match them all
# so a fake raising the macOS value behaves the same on every CI runner.
_ADDRESS_IN_USE = frozenset({errno.EADDRINUSE, 48, 98, 10048})


def _json(status: int, payload: Any) -> Response:
    return status, dict(_JSON), json.dumps(payload).encode("utf-8")


def _port_busy(exc: BaseException) -> bool:
    """The loopback callback port is taken, directly or under an AuthError."""
    for candidate in (exc, exc.__cause__):
        if isinstance(candidate, OSError) and candidate.errno in _ADDRESS_IN_USE:
            return True
    return False


def _explain_login_failure(exc: BaseException) -> str:
    if _port_busy(exc):
        return (
            f"Another Spotify login is still waiting. Close other {APP_NAME} windows and try again."
        )
    return explain_spotify_error(str(exc))


@dataclass
class _Attempt:
    url: str | None = None
    url_ready: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)


class SpotifyLogin:
    """Runs the loopback authorization flow off the request thread.

    The page POSTs to start, opens the returned URL itself, then polls
    :meth:`state`. One flow at a time: a second start while one is waiting
    hands back the same URL instead of binding a second listener.
    """

    def __init__(self, env_file: Path, auth_flow: Callable[..., tuple[str, str]]) -> None:
        self._env_file = env_file
        self._auth_flow = auth_flow
        self._lock = threading.Lock()
        self._state: LoginState = "idle"
        self._message = ""
        self._attempt: _Attempt | None = None

    def state(self) -> dict[str, str]:
        with self._lock:
            return {"state": self._state, "message": self._message}

    def start(self, secrets: Secrets) -> str:
        """Begin (or rejoin) a login; return the Spotify authorize URL."""
        with self._lock:
            attempt = self._attempt
            if attempt is None or self._state != "waiting":
                attempt = self._attempt = _Attempt()
                self._state, self._message = "waiting", "Waiting for you to log in to Spotify."
                threading.Thread(target=self._run, args=(attempt, secrets), daemon=True).start()
        attempt.url_ready.wait(timeout=_URL_TIMEOUT_SECONDS)
        if attempt.url is not None:
            return attempt.url
        state = self.state()
        if state["state"] == "error":
            raise SetupError(state["message"])
        raise SetupError("Spotify login didn't start. Try again.")

    def replace_app(self, client_id: str, store: Callable[[], bool]) -> bool:
        """Run ``store`` (which saves the Spotify app ``client_id``); returns
        what ``store`` returns.

        A login started for a *different* app is forgotten, so it is neither
        rejoined nor, if it finishes late, saved over the new one. Re-saving
        the same app (say, after fixing its Redirect URI) keeps a waiting
        login, so the next start rejoins it instead of colliding with its
        listener on the callback port.

        Holds the lock across ``store`` so a late login can't write its token
        between the app changing and the attempt being forgotten.
        """
        with self._lock:
            previous = load_secrets(self._env_file).spotify_client_id
            result = store()
            if previous != client_id.strip():
                self._attempt = None
                self._state, self._message = "idle", ""
        return result

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the current attempt finishes; False on timeout."""
        with self._lock:
            attempt = self._attempt
        return attempt is None or attempt.done.wait(timeout)

    def _run(self, attempt: _Attempt, secrets: Secrets) -> None:
        def opener(url: str) -> None:
            attempt.url = url
            attempt.url_ready.set()

        try:
            refresh_token, _scope = self._auth_flow(secrets, opener=opener)
            with self._lock:
                if self._attempt is attempt:  # else the app changed meanwhile
                    self._env_file.parent.mkdir(parents=True, exist_ok=True)
                    write_env(self._env_file, {"SPOTIFY_REFRESH_TOKEN": refresh_token})
        except Exception as exc:  # noqa: BLE001 - any failure must end in `error`, never hang
            self._finish(attempt, "error", _explain_login_failure(exc))
        else:
            self._finish(attempt, "ok", "Connected to Spotify.")

    def _finish(self, attempt: _Attempt, state: LoginState, message: str) -> None:
        with self._lock:
            if self._attempt is attempt:
                self._state, self._message = state, message
        attempt.url_ready.set()  # a flow that failed before the URL must not stall start()
        attempt.done.set()


def _status_payload(app: WebApp) -> dict[str, Any]:
    status = setup_status(app.paths)
    return asdict(status) | {
        "configured": status.configured,
        "redirect_uri": REDIRECT_URI,
        "default_library": str(default_library_dir()),
        "app_name": APP_NAME,
    }


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _post(app: WebApp, route: str, payload: dict[str, Any]) -> Response | None:
    paths = app.paths
    if route == "/api/setup/folder":
        folder = _text(payload, "path").strip()
        if not folder:
            raise SetupError("Choose a folder for your music.")
        save_library(paths, Path(folder))
        return _json(200, {"path": setup_status(paths).library_path})

    if route == "/api/setup/soulseek":
        if payload.get("generate") is True:
            user, password = generate_soulseek_credentials()
        else:
            user, password = _text(payload, "user"), _text(payload, "password")
        save_soulseek(paths, user, password)
        return _json(200, {"user": user.strip()})

    if route == "/api/setup/spotify-app":
        client_id = _text(payload, "client_id").strip()
        client_secret = _text(payload, "client_secret").strip()
        # Verified before taking the login lock: it is a network call.
        verify_spotify_app(client_id, client_secret, post=app.setup_post)
        login_required = app.spotify_login.replace_app(
            client_id, lambda: store_spotify_app(paths, client_id, client_secret)
        )
        return _json(200, {"ok": True, "login_required": login_required})

    if route == "/api/setup/spotify-login":
        secrets = load_secrets(paths.env_file)
        if not (secrets.spotify_client_id and secrets.spotify_client_secret):
            raise SetupError("Add your Spotify app's Client ID and secret first.")
        return _json(200, {"authorize_url": app.spotify_login.start(secrets)})

    if route == "/api/setup/playlist":
        try:
            spotify = app.spotify(load_secrets(paths.env_file))
        except SpotifyError as exc:
            raise SetupError(explain_spotify_error(str(exc))) from exc
        return _json(200, {"tracks": add_playlist(paths, _text(payload, "url"), spotify)})

    return None


def handle_setup(app: WebApp, method: str, route: str, body: bytes) -> Response | None:
    """Answer an ``/api/setup*`` request, or None for an unknown route.

    The caller has already done the origin check and, for writes, the token check.
    """
    if method == "GET":
        if route == "/api/setup":
            return _json(200, _status_payload(app))
        if route == "/api/setup/spotify-login":
            return _json(200, app.spotify_login.state())
        return None
    if method != "POST":
        return None

    try:
        payload = json.loads(body) if body else {}
    except json.JSONDecodeError:
        return _json(400, {"error": "body is not valid JSON"})
    if not isinstance(payload, dict):
        return _json(400, {"error": "body must be a JSON object"})
    try:
        return _post(app, route, payload)
    except SetupError as exc:
        return _json(400, {"error": str(exc)})
