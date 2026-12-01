# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ``app`` command: one entry point for the double-click launcher.

Probe the port first, so a second double-click reopens the copy that is already
running instead of failing to bind; otherwise serve the browser UI, open it,
and keep the library fresh while the window stays open.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable
from typing import Any, Literal, Protocol, TypeVar

from selecta import APP_NAME
from selecta.config import AppPaths, load_schedule
from selecta.setup_flow import setup_status
from selecta.web.runner import JobRunner, JobState
from selecta.web.server import WebApp, load_or_create_token, make_server

__all__ = ["PORT_BUSY", "ProbeResult", "app_url", "probe", "run_app", "start_periodic"]

ProbeResult = Literal["ours", "other", "free"]

PORT_BUSY = (
    "Port {port} is being used by another program. "
    "Close it (or restart your computer) and try again."
)

_HOST = "127.0.0.1"
# Generous: on Windows a refused loopback connect can take about a second
# (SYN retries), and a timeout reads as "another program" and refuses to start.
_PROBE_TIMEOUT_S = 5.0
# How often the timer looks up from its wait: a shortened interval, finished
# setup, or a stop request is noticed within this, never a whole interval late.
_POLL_S = 60.0

_log = logging.getLogger(APP_NAME)


def _open(url: str) -> bytes:
    """GET ``url`` directly. Never via the user's HTTP proxy: urlopen's default
    opener would send this loopback probe to it, and the proxy's answer would
    be mistaken for whoever holds the port."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=_PROBE_TIMEOUT_S) as response:
        body: bytes = response.read()
    return body


def _fetch_json(url: str) -> dict[str, Any] | None:
    """GET ``url``: the JSON object it returns, or None for any other answer.

    Raises ConnectionRefusedError when nothing is listening; every other
    failure means *something* holds the port, so it propagates as-is.
    """
    try:
        body = _open(url)
    except urllib.error.HTTPError:
        return None  # an HTTP server, just not ours
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            raise exc.reason from None
        raise
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def probe(
    port: int, *, fetch: Callable[[str], dict[str, Any] | None] = _fetch_json
) -> ProbeResult:
    """Who has ``port``: a running copy of this app, another program, or no one."""
    try:
        payload = fetch(f"http://{_HOST}:{port}/api/health")
    except ConnectionRefusedError:
        return "free"
    except Exception:  # noqa: BLE001 - a listener that isn't HTTP still holds the port
        return "other"
    if payload is not None and payload.get("app") == APP_NAME:
        return "ours"
    return "other"


def app_url(port: int, token: str) -> str:
    return f"http://{_HOST}:{port}/?token={token}"


class _Runner(Protocol):
    def state(self) -> JobState: ...
    def try_start(self, step: str) -> bool: ...


def _try_fetch(runner: _Runner, why: str) -> None:
    """Start a full run unless one is already going. Never raises."""
    try:
        # The state check is a cheap early out; try_start is the atomic one.
        if runner.state().status == "running" or not runner.try_start("run"):
            _log.info("skipping the %s fetch: a run is already in progress", why)
    except Exception:  # noqa: BLE001 - the timer must outlive one bad start
        _log.exception("couldn't start the %s fetch", why)


_FALLBACK_S = 360 * 60.0
_T = TypeVar("_T")


def _safely(read: Callable[[], _T], *, default: _T) -> _T:
    try:
        return read()
    except Exception:  # noqa: BLE001 - logged; the timer carries on
        _log.exception("the new-music timer couldn't read its settings")
        return default


def start_periodic(
    runner: _Runner,
    interval_s: Callable[[], float],
    stop: threading.Event,
    *,
    ready: Callable[[], bool],
    clock: Callable[[], float] = time.monotonic,
    poll_s: float = _POLL_S,
) -> threading.Thread:
    """Fetch every ``interval_s()`` seconds until ``stop`` is set.

    ``interval_s`` is re-read on every wake-up, so a change made on the
    dashboard applies without a restart. Nothing starts until ``ready()``
    (setup finished); the moment it first turns true, a fetch starts right
    away. A due fetch is skipped, not queued, while a job is running.
    """

    # Read on the caller's thread, before the timer starts, so setup that
    # finishes before the first wake-up still counts as "just finished".
    launched_ready = _safely(ready, default=False)

    def loop() -> None:
        last = clock()
        was_ready = launched_ready
        while True:
            remaining = last + _safely(interval_s, default=_FALLBACK_S) - clock()
            if stop.wait(min(remaining, poll_s) if remaining > 0 else poll_s):
                return
            try:
                is_ready = ready()
                just_finished_setup = is_ready and not was_ready
                was_ready = is_ready
                if not is_ready:
                    continue
                if not just_finished_setup and clock() - last < interval_s():
                    continue
            except Exception:  # noqa: BLE001 - a bad read must not kill the timer
                _log.exception("the new-music timer hit a problem; it will try again")
                continue
            last = clock()
            _try_fetch(runner, "scheduled")

    thread = threading.Thread(target=loop, name=f"{APP_NAME}-timer", daemon=True)
    thread.start()
    return thread


class _Server(Protocol):
    def serve_forever(self) -> None: ...
    def server_close(self) -> None: ...


def run_app(
    paths: AppPaths,
    port: int,
    dispatch: Callable[[str], None],
    *,
    say: Callable[[str], None],
    probe_port: Callable[[int], ProbeResult] | None = None,
    open_browser: Callable[[str], object] | None = None,
    bind: Callable[[WebApp, str, int], _Server] | None = None,
    ready: Callable[[], bool] | None = None,
) -> int:
    """Run the app until Ctrl-C or the window closes. Returns the exit code.

    Seams default at call time (not definition time) so tests can patch the
    module attributes as well as pass fakes.
    """
    probe_port = probe_port or probe
    open_browser = open_browser or webbrowser.open
    bind = bind or make_server
    ready = ready or (lambda: setup_status(paths).configured)

    token = load_or_create_token(paths)
    url = app_url(port, token)
    found = probe_port(port)
    if found == "ours":
        open_browser(url)
        say(f"{APP_NAME} is already running. It's open in your browser.")
        return 0
    if found == "other":
        say(PORT_BUSY.format(port=port))
        return 1

    web_app = WebApp(paths=paths, token=token)
    runner = JobRunner(paths, dispatch)
    web_app.runner = runner
    try:
        server = bind(web_app, _HOST, port)
    except OSError:  # lost a race for the port since the probe
        say(PORT_BUSY.format(port=port))
        return 1

    say(f"{APP_NAME} is running in your browser. Close this window to stop it.")
    say(f"If the browser didn't open, go to {url}")
    open_browser(url)
    if load_schedule(paths.config_dir).fetch_on_open and _safely(ready, default=False):
        _try_fetch(runner, "on-open")
    stop = threading.Event()
    start_periodic(
        runner,
        lambda: load_schedule(paths.config_dir).interval_minutes * 60.0,
        stop,
        ready=ready,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        say("Stopped.")
    finally:
        stop.set()
        server.server_close()
    return 0
