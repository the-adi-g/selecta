# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTP layer for the browser UI.

Deliberately dumb: parse a request, call a pipeline step or a Database method,
serialise the result. Anything that starts accumulating logic here belongs in
selecta.pipeline or selecta.sources instead, where the CLI can reach it too —
otherwise the two front-ends drift.

Written on the standard library so the project gains no dependency, and so
license discipline (an AGPL repo vetting every import) stays a non-issue.
"""

from __future__ import annotations

import json
import logging
import os
import queue as _queue
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

from selecta import APP_NAME, __version__
from selecta.config import (
    AppPaths,
    ConfigError,
    load_schedule,
    load_secrets,
    load_settings,
    load_watchlist,
    make_private,
)
from selecta.db import Database, TrackStatus
from selecta.setup_flow import PostStatus, spotify_token_status
from selecta.spotify_auth import run_auth_flow
from selecta.web.runner import JobRunner
from selecta.web.setup_api import SpotifyLogin, handle_setup

if TYPE_CHECKING:
    from selecta.config import Secrets
    from selecta.spotify import SpotifyAPI

__all__ = [
    "WebApp",
    "build_status",
    "load_or_create_token",
    "make_server",
    "new_token",
    "open_folder",
    "plain_summary",
]

_STATIC_DIR = Path(__file__).parent / "static"
_STATIC = _STATIC_DIR / "index.html"
_JSON = {"Content-Type": "application/json; charset=utf-8"}
_HTML = {"Content-Type": "text/html; charset=utf-8"}

# Hosts that count as "us". A cross-origin caller is refused before routing.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_SSE = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
}
# Long enough to stay quiet on an idle pipeline, short enough that a browser
# that navigated away is noticed rather than held open forever.
_SSE_HEARTBEAT_SECONDS = 15.0

# Returned in place of a body when the route streams instead of answering once.
_STREAM = b"<sse>"

Response = tuple[int, dict[str, str], bytes]

_BUSY = "A music check is already in progress. Wait for it to finish, then try again."
_UNEXPECTED = (
    f"Something went wrong. Close {APP_NAME} and double-click Start again; if it keeps "
    f"happening, send a screenshot of this page to whoever gave you {APP_NAME}."
)

# A child of the app logger: its records reach the log file and the log pane.
_log = logging.getLogger(f"{APP_NAME}.web")


def new_token() -> str:
    """A fresh random secret. Never logged; persisted only by load_or_create_token."""
    return secrets.token_urlsafe(32)


_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,}")


def _read_token(path: Path) -> str | None:
    """The stored token if it is well-formed, else None."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text if _TOKEN_RE.fullmatch(text) else None


def load_or_create_token(paths: AppPaths) -> str:
    """The UI token, stable across launches so a second launch can reopen the
    same page. Stored owner-only in the data dir. A missing, empty or corrupt
    file is replaced; creation is atomic (private temp file, then link/replace)
    so a concurrent launch never reads a partial file and the first valid
    writer wins."""
    path = paths.data_dir / "web-token"
    existing = _read_token(path)
    if existing:
        make_private(path)
        return existing

    paths.data_dir.mkdir(parents=True, exist_ok=True)
    token = new_token()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
        make_private(tmp)
        # Someone may have created a valid token since our first look.
        winner = _read_token(path)
        if winner:
            make_private(path)
            return winner
        if path.exists():  # corrupt leftover: overwrite it
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)  # atomic and refuses to clobber a racer
            except FileExistsError:
                winner = _read_token(path)
                if winner:
                    make_private(path)
                    return winner
                os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return token


def plain_summary(counts: Mapping[str, int]) -> str:
    """One human sentence for the dashboard header."""
    ready = counts.get(TrackStatus.READY.value, 0)
    looking = counts.get(TrackStatus.WANTED.value, 0)
    parts = []
    if ready:
        parts.append(f"{ready} {'song' if ready == 1 else 'songs'} ready")
    if looking:
        parts.append(f"{looking} still looking")
    return " · ".join(parts) or "No songs yet"


def open_folder(path: Path, *, opener: Callable[[list[str]], object] | None = None) -> None:
    """Show ``path`` in the system file manager."""
    if opener is None and sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined,unused-ignore]  # noqa: S606
        return
    command = ["open" if sys.platform == "darwin" else "xdg-open", str(path)]
    (opener or subprocess.Popen)(command)


def build_status(db: Database) -> dict[str, Any]:
    """Everything the status panel shows. Pure serialisation of existing reads."""
    last = db.last_sync_run()
    return {
        "tracks": db.status_counts(),
        "summary": plain_summary(db.status_counts()),
        "missed": len(db.missed_tracks()),
        "stale_memberships": len(db.stale_memberships()),
        "last_sync": None if last is None else last.started_at,
    }


def _json(status: int, payload: Any) -> Response:
    return status, dict(_JSON), json.dumps(payload).encode("utf-8")


def _frame(event: str, data: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def sse_frames(app: WebApp, stop: threading.Event) -> Iterator[bytes]:
    """Current state, then the buffered backlog, then live lines.

    Server-sent events rather than WebSockets: the traffic is one-directional,
    and this is a few lines of framing over plain HTTP instead of a hand-rolled
    handshake and frame protocol.
    """
    runner = app.runner
    state = asdict(runner.state()) if runner else {"status": "idle", "step": None, "error": None}
    yield _frame("state", state)
    if runner is None:
        return
    sub = runner.logs.subscribe()
    try:
        for line in runner.logs.lines():
            yield _frame("log", line)
        last_state = state
        while not stop.is_set():
            try:
                yield _frame("log", sub.get(timeout=_SSE_HEARTBEAT_SECONDS))
            except _queue.Empty:
                yield b": keep-alive\n\n"
            current = asdict(runner.state())
            if current != last_state:
                last_state = current
                yield _frame("state", current)
    finally:
        runner.logs.unsubscribe(sub)


def _default_spotify(secrets: Secrets) -> SpotifyAPI:
    from selecta.spotify import connect

    return connect(secrets)


@dataclass
class WebApp:
    paths: AppPaths
    token: str
    # The port the server is bound to; make_server fills it in. Until then no
    # Host is accepted (see _host_ok).
    port: int | None = None
    runner: JobRunner | None = None
    spotify: Callable[[Secrets], SpotifyAPI] = _default_spotify
    auth_flow: Callable[..., tuple[str, str]] = run_auth_flow
    setup_post: PostStatus = spotify_token_status
    spotify_login: SpotifyLogin = field(init=False, repr=False)

    def __post_init__(self) -> None:
        # Late-bound through a lambda so replacing ``auth_flow`` after
        # construction (as tests do) still takes effect.
        self.spotify_login = SpotifyLogin(
            self.paths.env_file, lambda *args, **kwargs: self.auth_flow(*args, **kwargs)
        )

    # -- security --------------------------------------------------------- #

    def _host_ok(self, headers: dict[str, str]) -> bool:
        """Reject DNS rebinding.

        A hostile page can point its own name at 127.0.0.1; the browser then
        treats us as that page's origin, so the Origin check passes. The Host
        header still carries the hostile name, so accept only our own.
        """
        if self.port is None:
            return False
        lowered = {k.lower(): v for k, v in headers.items()}
        host = lowered.get("host", "").strip().lower()
        return host in {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def _origin_ok(self, headers: dict[str, str]) -> bool:
        """Reject cross-origin callers.

        Binding loopback is not sufficient once the API can mutate state: any
        page open in the same browser could POST here and the user would never
        see it. A same-origin request either omits Origin or sends our own.
        """
        origin = headers.get("Origin") or headers.get("origin")
        if origin is None:
            return True
        return urlparse(origin).hostname in _LOCAL_HOSTS

    def _token_ok(self, headers: dict[str, str]) -> bool:
        """Bearer auth, so neither this nor the page hardcodes the app name."""
        lowered = {k.lower(): v for k, v in headers.items()}
        header = lowered.get("authorization", "")
        scheme, _, supplied = header.partition(" ")
        if scheme.lower() != "bearer":
            return False
        return secrets.compare_digest(supplied, self.token)

    # -- routing ---------------------------------------------------------- #

    def handle(self, method: str, path: str, headers: dict[str, str], body: bytes) -> Response:
        if not self._host_ok(headers):
            return _json(400, {"error": "Open this page with the link the app's window shows."})
        if not self._origin_ok(headers):
            return _json(403, {"error": "cross-origin request rejected"})

        route = urlparse(path).path.rstrip("/") or "/"

        if route == "/api/setup" or route.startswith("/api/setup/"):
            if method != "GET" and not self._token_ok(headers):
                return _json(403, {"error": "missing or invalid token"})
            answer = handle_setup(self, method, route, body)
            return answer or _json(404, {"error": f"no such endpoint: {route}"})

        if method == "GET":
            read = self._handle_read(route)
            if read is not None:
                return read

        if method in {"POST", "DELETE"} and route.startswith("/api/"):
            if not self._token_ok(headers):
                return _json(403, {"error": "missing or invalid token"})
            return self._handle_write(method, route, body)

        return _json(404, {"error": f"no such endpoint: {route}"})

    def _handle_read(self, route: str) -> Response | None:
        if route == "/":
            return 200, dict(_HTML), _STATIC.read_bytes()
        if route == "/setup":
            return 200, dict(_HTML), (_STATIC_DIR / "setup.html").read_bytes()
        if route == "/api/health":
            return _json(200, {"app": APP_NAME, "version": __version__})
        if route == "/api/status":
            with Database.open(self.paths.db_path) as db:
                payload = build_status(db)
            payload["interval_hours"] = load_schedule(self.paths.config_dir).interval_minutes / 60
            return _json(200, payload)
        if route == "/api/watchlist":
            watchlist = load_watchlist(self.paths.config_dir)
            return _json(
                200,
                {"sources": [{"source": e.source, "name": e.name} for e in watchlist.entries]},
            )
        if route == "/api/events":
            return 200, dict(_SSE), _STREAM
        if route == "/api/queue":
            with Database.open(self.paths.db_path) as db:
                wanted = db.tracks_by_status(TrackStatus.WANTED)
            return _json(
                200,
                {"wanted": [{"id": t.id, "track": t.label, "note": t.note} for t in wanted]},
            )
        return None

    def _handle_write(self, method: str, route: str, body: bytes) -> Response:
        # Imported here rather than at module scope: these pull in the pipeline,
        # and a read-only request should not pay for it.
        from selecta.catalog import enqueue as enqueue_track
        from selecta.locking import AlreadyRunning
        from selecta.sources import SourceError, add_source, unwatch_source
        from selecta.spotify import SpotifyError

        try:
            payload = json.loads(body) if body else {}
        except json.JSONDecodeError:
            return _json(400, {"error": "body is not valid JSON"})

        if method == "POST" and route.startswith("/api/jobs/"):
            if self.runner is None:
                return _json(503, {"error": "no job runner"})
            step = route.rsplit("/", 1)[-1]
            try:
                self.runner.start(step)
            except ValueError as exc:
                return _json(400, {"error": str(exc)})
            except AlreadyRunning:
                return _json(409, {"error": _BUSY})
            return _json(202, {"step": step})

        if method == "POST" and route == "/api/open-folder":
            folder = load_settings(self.paths.config_dir).library.path.expanduser()
            folder.mkdir(parents=True, exist_ok=True)
            open_folder(folder)
            return _json(200, {"path": str(folder)})

        if method == "POST" and route == "/api/settings/interval":
            return self._set_interval(payload)

        if method == "POST" and route == "/api/watchlist":
            try:
                added = add_source(
                    self.paths.config_dir,
                    str(payload.get("source", "")),
                    name=payload.get("name") or None,
                )
            except SourceError as exc:
                return _json(400, {"error": str(exc)})
            return _json(201, {"source": added.source, "total": added.total})

        if method == "DELETE" and route.startswith("/api/watchlist/"):
            source = unquote(route[len("/api/watchlist/") :])
            with Database.open(self.paths.db_path) as db:
                try:
                    unwatched = unwatch_source(db, self.paths.config_dir, source)
                except SourceError as exc:
                    return _json(404, {"error": str(exc)})
            return _json(200, {"source": unwatched.source, "marked": unwatched.marked})

        if method == "POST" and route == "/api/queue":
            raw = str(payload.get("source", "")).strip()
            if not raw:
                return _json(400, {"error": "source is required"})
            try:
                api = self.spotify(load_secrets(self.paths.env_file))
                with Database.open(self.paths.db_path) as db:
                    queued = enqueue_track(db, raw, api)
            except SpotifyError as exc:
                return _json(400, {"error": str(exc)})
            return _json(201, {"outcome": queued.outcome, "track": queued.track.label})

        return _json(404, {"error": f"no such endpoint: {route}"})

    def _set_interval(self, payload: Any) -> Response:
        """How often the app checks for new music, in whole hours (1-24)."""
        from selecta.wizard import write_settings

        hours = payload.get("hours") if isinstance(payload, dict) else None
        if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 24:
            return _json(400, {"error": "Pick a number of hours between 1 and 24."})
        try:
            # The file alone, not env overrides, so saving never bakes them in.
            current = load_settings(self.paths.config_dir, env={})
        except ConfigError:
            return _json(400, {"error": "Finish setting up first, then try again."})
        schedule = current.schedule.model_copy(update={"interval_minutes": hours * 60})
        write_settings(
            self.paths.settings_file, current.model_copy(update={"schedule": schedule})
        )
        return _json(200, {"hours": hours})


class _Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}-web"

    @property
    def _app(self) -> WebApp:
        app: WebApp = self.server.app  # type: ignore[attr-defined]
        return app

    def _dispatch(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            status, headers, payload = self._app.handle(
                method, self.path, dict(self.headers.items()), body
            )
        except Exception:
            # An unplugged drive, a locked database, an unwritable .env: say so
            # plainly instead of dropping the connection, which the page would
            # misreport as "can't reach the app". The path only: the query can
            # carry the token.
            _log.exception("%s %s failed", method, urlparse(self.path).path)
            status, headers, payload = _json(500, {"error": _UNEXPECTED})
        if payload == _STREAM:
            self._stream(status, headers)
            return
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _stream(self, status: int, headers: dict[str, str]) -> None:
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        stop = threading.Event()
        try:
            for chunk in sse_frames(self._app, stop):
                self.wfile.write(chunk)
                self.wfile.flush()
        except ConnectionError:
            # The browser navigated away. Windows says ConnectionAbortedError
            # (WinError 10053); POSIX says BrokenPipeError or ConnectionResetError.
            pass
        finally:
            stop.set()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's contract
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def log_message(self, format: str, *args: Any) -> None:
        pass  # the app logger already records everything worth recording


class _Server(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        """The stock version prints a traceback to the console window. A closed
        tab is routine; anything else goes to the log, not over the window."""
        exc = sys.exc_info()[1]
        if isinstance(exc, ConnectionError):
            return
        _log.exception("request from %s failed", client_address)


def make_server(app: WebApp, host: str, port: int) -> ThreadingHTTPServer:
    """Threading is mandatory, not a nicety: one held-open SSE connection would
    block every other request on a single-threaded server."""
    server = _Server((host, port), _Handler)
    server.app = app  # type: ignore[attr-defined]
    app.port = server.server_address[1]  # port 0 binds a free one
    return server
