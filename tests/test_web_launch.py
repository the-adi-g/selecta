"""`app`: probe the port, reuse a running copy, serve, and fetch on a timer.

No real browser, no real server socket, no real waiting: every seam is faked.
"""

from __future__ import annotations

import socket
import threading
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from selecta import APP_NAME
from selecta.config import AppPaths, ScheduleSettings, load_settings
from selecta.web import launch
from selecta.web.launch import PORT_BUSY, app_url, probe, run_app, start_periodic
from selecta.web.runner import JobState
from selecta.web.server import WebApp, load_or_create_token
from selecta.wizard import write_settings


def _paths(tmp_path: Path) -> AppPaths:
    return AppPaths(config_dir=tmp_path / "config", data_dir=tmp_path / "data")


# -- probe ---------------------------------------------------------------- #


def test_probe_recognises_a_running_copy_of_us() -> None:
    seen: list[str] = []

    def fetch(url: str) -> dict[str, Any] | None:
        seen.append(url)
        return {"app": APP_NAME, "version": "1"}

    assert probe(8765, fetch=fetch) == "ours"
    assert seen == ["http://127.0.0.1:8765/api/health"]


@pytest.mark.parametrize("answer", [{"app": "something-else"}, {}, None])
def test_probe_calls_any_other_answer_another_program(answer: dict[str, Any] | None) -> None:
    assert probe(8765, fetch=lambda _url: answer) == "other"


def test_probe_reports_a_refused_connection_as_free() -> None:
    def refused(_url: str) -> dict[str, Any] | None:
        raise ConnectionRefusedError

    assert probe(8765, fetch=refused) == "free"


def test_probe_treats_a_listener_that_is_not_http_as_other() -> None:
    def garbage(_url: str) -> dict[str, Any] | None:
        raise ConnectionResetError

    assert probe(8765, fetch=garbage) == "other"


def test_fetch_json_maps_urllib_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_a: object, **_k: object) -> object:
        raise urllib.error.URLError(ConnectionRefusedError(61, "refused"))

    monkeypatch.setattr(launch, "_open", refused)
    with pytest.raises(ConnectionRefusedError):
        launch._fetch_json("http://127.0.0.1:1/api/health")

    def http_404(*_a: object, **_k: object) -> object:
        raise urllib.error.HTTPError("u", 404, "nope", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(launch, "_open", http_404)
    assert launch._fetch_json("http://127.0.0.1:1/api/health") is None


def test_probe_goes_straight_to_loopback_not_through_a_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(var, "http://proxy.invalid:3128")
    for var in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    dialled: list[tuple[object, object]] = []

    def refuse(address: object, timeout: object = None, *_a: object, **_k: object) -> object:
        dialled.append((address, timeout))
        raise ConnectionRefusedError(61, "Connection refused")

    monkeypatch.setattr(socket, "create_connection", refuse)
    assert probe(8765) == "free"
    # Straight to us, and patient enough for a slow refusal on Windows.
    assert dialled == [(("127.0.0.1", 8765), 5.0)]


def test_app_url_carries_the_token() -> None:
    assert app_url(8765, "abc") == "http://127.0.0.1:8765/?token=abc"


# -- run_app -------------------------------------------------------------- #


class FakeServer:
    def __init__(self, on_serve: Any = None) -> None:
        self.served = False
        self.closed = False
        self._on_serve = on_serve

    def serve_forever(self) -> None:
        self.served = True
        if self._on_serve is not None:
            self._on_serve()

    def server_close(self) -> None:
        self.closed = True


def _no_bind(*_a: object) -> FakeServer:
    raise AssertionError("must not bind")


def test_a_running_copy_is_reopened_not_rebound(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    opened: list[str] = []
    said: list[str] = []
    code = run_app(
        paths, 8765, lambda _s: None, say=said.append,
        probe_port=lambda _p: "ours", open_browser=opened.append, bind=_no_bind,
    )
    assert code == 0
    assert opened == [app_url(8765, load_or_create_token(paths))]


def test_another_program_on_the_port_is_a_plain_error(tmp_path: Path) -> None:
    said: list[str] = []
    opened: list[str] = []
    code = run_app(
        _paths(tmp_path), 8765, lambda _s: None, say=said.append,
        probe_port=lambda _p: "other", open_browser=opened.append, bind=_no_bind,
    )
    assert code == 1 and opened == []
    assert said == [
        "Port 8765 is being used by another program. "
        "Close it (or restart your computer) and try again."
    ]
    assert said[0] == PORT_BUSY.format(port=8765)


def test_losing_the_bind_race_is_the_same_plain_error(tmp_path: Path) -> None:
    def taken(*_a: object) -> FakeServer:
        raise OSError(48, "Address already in use")

    said: list[str] = []
    code = run_app(
        _paths(tmp_path), 8765, lambda _s: None, say=said.append,
        probe_port=lambda _p: "free", open_browser=lambda _u: None, bind=taken,
    )
    assert code == 1 and said == [PORT_BUSY.format(port=8765)]


def _configure(paths: AppPaths, *, fetch_on_open: bool = True) -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    (paths.config_dir / "settings.yaml").write_text(
        f"library:\n  path: {paths.data_dir / 'lib'}\n"
        f"schedule:\n  fetch_on_open: {str(fetch_on_open).lower()}\n",
        encoding="utf-8",
    )


def test_a_configured_app_serves_opens_and_fetches_once(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _configure(paths)
    steps: list[str] = []
    ran = threading.Event()

    def dispatch(step: str) -> None:
        steps.append(step)
        ran.set()

    server = FakeServer(on_serve=lambda: ran.wait(5))
    opened: list[str] = []
    said: list[str] = []
    code = run_app(
        paths, 8765, dispatch, say=said.append, probe_port=lambda _p: "free",
        open_browser=opened.append, bind=lambda *_a: server, ready=lambda: True,
    )
    assert code == 0
    assert server.served and server.closed
    assert opened == [app_url(8765, load_or_create_token(paths))]
    assert steps == ["run"]
    assert said[0] == f"{APP_NAME} is running in your browser. Close this window to stop it."


class Capture:
    """A bind seam that keeps the WebApp, so a test can inspect its runner."""

    def __init__(self) -> None:
        self.app: WebApp | None = None

    def __call__(self, app: WebApp, _host: str, _port: int) -> FakeServer:
        self.app = app
        return FakeServer()

    def runner_state(self) -> str:
        assert self.app is not None and self.app.runner is not None
        self.app.runner.wait(5)  # a started job has finished before we look
        return self.app.runner.state().status


def test_fetch_on_open_can_be_turned_off(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _configure(paths, fetch_on_open=False)
    steps: list[str] = []
    bind = Capture()
    run_app(
        paths, 8765, steps.append, say=lambda _m: None, probe_port=lambda _p: "free",
        open_browser=lambda _u: None, bind=bind, ready=lambda: True,
    )
    assert bind.runner_state() == "idle" and steps == []


def test_an_unconfigured_app_opens_without_fetching(tmp_path: Path) -> None:
    steps: list[str] = []
    opened: list[str] = []
    bind = Capture()
    code = run_app(
        _paths(tmp_path), 8765, steps.append, say=lambda _m: None,
        probe_port=lambda _p: "free", open_browser=opened.append,
        bind=bind, ready=lambda: False,
    )
    assert code == 0 and len(opened) == 1
    assert bind.runner_state() == "idle" and steps == []


def test_ctrl_c_stops_cleanly(tmp_path: Path) -> None:
    def interrupt() -> None:
        raise KeyboardInterrupt

    server = FakeServer(on_serve=interrupt)
    code = run_app(
        _paths(tmp_path), 8765, lambda _s: None, say=lambda _m: None,
        probe_port=lambda _p: "free", open_browser=lambda _u: None,
        bind=lambda *_a: server, ready=lambda: False,
    )
    assert code == 0 and server.closed


# -- start_periodic ------------------------------------------------------- #


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class FakeStop(threading.Event):
    """``wait`` advances the fake clock instead of sleeping; stops after N waits."""

    def __init__(self, clock: FakeClock, waits: int) -> None:
        super().__init__()
        self.clock = clock
        self.remaining = waits
        self.timeouts: list[float] = []

    def wait(self, timeout: float | None = None) -> bool:
        assert timeout is not None and timeout > 0
        self.timeouts.append(timeout)
        if self.remaining <= 0:
            return True
        self.remaining -= 1
        self.clock.now += timeout
        return False


class FakeRunner:
    """Records every try_start; ``on_start`` may return False to refuse one."""

    def __init__(self, status: str = "idle", on_start: Any = None) -> None:
        self.status = status
        self.started: list[tuple[str, float]] = []
        self.on_start = on_start
        self.clock: FakeClock | None = None

    def state(self) -> JobState:
        return JobState(status=self.status)

    def try_start(self, step: str) -> bool:
        self.started.append((step, self.clock.now if self.clock else 0.0))
        if self.on_start is not None:
            return self.on_start() is not False
        return True


def _drive(runner: FakeRunner, *, interval: Any, ready: Any, waits: int) -> FakeStop:
    clock = FakeClock()
    runner.clock = clock
    stop = FakeStop(clock, waits)
    thread = start_periodic(
        runner, interval, stop, ready=ready, clock=clock, poll_s=60.0  # type: ignore[arg-type]
    )
    thread.join(5)
    assert not thread.is_alive()
    return stop


def test_periodic_fetches_every_interval() -> None:
    runner = FakeRunner()
    _drive(runner, interval=lambda: 100.0, ready=lambda: True, waits=7)
    assert [t for _s, t in runner.started] == [100.0, 200.0, 300.0]
    assert {s for s, _t in runner.started} == {"run"}


def test_periodic_never_overlaps_a_running_job() -> None:
    runner = FakeRunner(status="running")
    _drive(runner, interval=lambda: 100.0, ready=lambda: True, waits=10)
    assert runner.started == []


def test_periodic_never_fetches_before_setup_is_done() -> None:
    runner = FakeRunner()
    _drive(runner, interval=lambda: 100.0, ready=lambda: False, waits=20)
    assert runner.started == []


def test_periodic_fetches_as_soon_as_setup_finishes() -> None:
    answers = iter([False, False, False, True])  # launch, 60 s, 120 s, 180 s
    runner = FakeRunner()
    _drive(runner, interval=lambda: 1000.0, ready=lambda: next(answers, True), waits=3)
    assert [t for _s, t in runner.started] == [180.0]


def test_periodic_picks_up_a_changed_interval_on_the_next_cycle() -> None:
    interval = [100.0]
    runner = FakeRunner(on_start=lambda: interval.__setitem__(0, 10.0))
    _drive(runner, interval=lambda: interval[0], ready=lambda: True, waits=4)
    assert [t for _s, t in runner.started] == [100.0, 110.0, 120.0]


def test_periodic_shortened_interval_applies_without_waiting_out_the_old_one() -> None:
    runner = FakeRunner()

    def interval() -> float:
        # An hour in, the user switches from every 6 hours to every 30 minutes.
        return 1800.0 if runner.clock and runner.clock.now >= 3600 else 6 * 3600.0

    _drive(runner, interval=interval, ready=lambda: True, waits=61)
    assert [t for _s, t in runner.started] == [3600.0]


def test_periodic_wakes_promptly_when_stopped() -> None:
    runner = FakeRunner()
    stop = _drive(runner, interval=lambda: 6 * 3600.0, ready=lambda: True, waits=0)
    assert len(stop.timeouts) == 1 and runner.started == []


def test_periodic_fetches_when_setup_finishes_before_the_first_wake() -> None:
    answers = iter([False])  # unconfigured at launch, configured by the first wake
    runner = FakeRunner()
    _drive(runner, interval=lambda: 6 * 3600.0, ready=lambda: next(answers, True), waits=3)
    assert [t for _s, t in runner.started] == [60.0]


def test_periodic_survives_a_failing_settings_read() -> None:
    calls = {"n": 0}

    def flaky() -> bool:
        calls["n"] += 1
        if calls["n"] == 2:  # the first wake: e.g. .env unreadable mid-write
            raise OSError("settings unreadable")
        return True

    runner = FakeRunner()
    _drive(runner, interval=lambda: 100.0, ready=flaky, waits=4)
    assert [t for _s, t in runner.started] == [100.0, 200.0]


def test_periodic_survives_a_failing_interval_read() -> None:
    calls = {"n": 0}

    def flaky() -> float:
        calls["n"] += 1
        if calls["n"] == 3:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")
        return 100.0

    runner = FakeRunner()
    _drive(runner, interval=flaky, ready=lambda: True, waits=4)
    # The failed read costs one poll (fallback interval); the timer carries on.
    assert [t for _s, t in runner.started] == [120.0, 220.0]


def test_periodic_survives_a_cli_run_holding_the_lock() -> None:
    calls = {"n": 0}

    def busy() -> bool:
        calls["n"] += 1
        return calls["n"] != 1  # the first attempt finds the lock taken

    runner = FakeRunner(on_start=busy)
    _drive(runner, interval=lambda: 100.0, ready=lambda: True, waits=4)
    assert [t for _s, t in runner.started] == [100.0, 200.0]


# -- settings ------------------------------------------------------------- #


def test_schedule_round_trips_through_write_settings(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _configure(paths)
    settings = load_settings(paths.config_dir, env={})
    changed = settings.model_copy(
        update={"schedule": ScheduleSettings(interval_minutes=120, fetch_on_open=False)}
    )
    write_settings(paths.settings_file, changed)
    again = load_settings(paths.config_dir, env={})
    assert again.schedule.interval_minutes == 120
    assert again.schedule.fetch_on_open is False
