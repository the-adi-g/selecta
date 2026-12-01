"""HTTP layer: routing, auth, and payload shapes."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

import pytest

from selecta import APP_NAME, __version__
from selecta.config import AppPaths
from selecta.db import Database
from selecta.web.server import (
    WebApp,
    build_status,
    load_or_create_token,
    open_folder,
    plain_summary,
)

TOKEN = "test-token"


def _app(tmp_path: Path) -> WebApp:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    paths = AppPaths(config_dir=config_dir, data_dir=tmp_path / "data")
    return WebApp(paths=paths, token=TOKEN, port=8765)


def _get(app: WebApp, path: str, **headers: str) -> tuple[int, object]:
    status, _hdrs, body = app.handle("GET", path, {"Host": "127.0.0.1:8765", **headers}, b"")
    return status, (json.loads(body) if body else None)


def test_status_reports_counts(tmp_path: Path) -> None:
    from conftest import track

    db = Database.open(":memory:")
    miss = db.add_wanted(track("Glue"))
    db.record_attempt(miss, "no matching results")
    payload = build_status(db)
    assert payload["tracks"]["wanted"] == 1 and payload["missed"] == 1
    assert "last_sync" in payload


def test_index_is_served(tmp_path: Path) -> None:
    status, _hdrs, body = _app(tmp_path).handle("GET", "/", {"Host": "127.0.0.1:8765"}, b"")
    assert status == 200
    assert b"<!doctype html" in body.lower()


def test_status_endpoint_round_trips(tmp_path: Path) -> None:
    status, payload = _get(_app(tmp_path), "/api/status")
    assert status == 200
    assert isinstance(payload, dict) and "tracks" in payload


def test_unknown_path_is_json_404(tmp_path: Path) -> None:
    status, payload = _get(_app(tmp_path), "/api/nope")
    assert status == 404
    assert isinstance(payload, dict) and "error" in payload


def test_foreign_origin_is_rejected(tmp_path: Path) -> None:
    status, payload = _get(_app(tmp_path), "/api/status", Origin="http://evil.example")
    assert status == 403
    assert isinstance(payload, dict) and "error" in payload


def test_our_own_origin_is_accepted(tmp_path: Path) -> None:
    status, _payload = _get(_app(tmp_path), "/api/status", Origin="http://127.0.0.1:8765")
    assert status == 200


def test_write_without_a_token_is_rejected(tmp_path: Path) -> None:
    app = _app(tmp_path)
    status, _hdrs, _body = app.handle(
        "POST", "/api/jobs/ingest", {"Host": "127.0.0.1:8765"}, b"{}"
    )
    assert status == 403


def test_write_with_a_wrong_token_is_rejected(tmp_path: Path) -> None:
    app = _app(tmp_path)
    status, _hdrs, _body = app.handle(
        "POST",
        "/api/jobs/ingest",
        {"Host": "127.0.0.1:8765", "Authorization": "Bearer guessed"},
        b"{}",
    )
    assert status == 403


def test_watchlist_is_listed(tmp_path: Path) -> None:
    status, payload = _get(_app(tmp_path), "/api/watchlist")
    assert status == 200
    assert isinstance(payload, dict) and payload["sources"] == []


def test_queue_is_listed(tmp_path: Path) -> None:
    status, payload = _get(_app(tmp_path), "/api/queue")
    assert status == 200
    assert isinstance(payload, dict) and payload["wanted"] == []


def test_sse_replays_state_then_backlog(tmp_path: Path) -> None:
    import threading

    from selecta.web.runner import JobRunner
    from selecta.web.server import sse_frames

    app = _app(tmp_path)
    app.runner = JobRunner(app.paths, lambda _step: None)
    app.runner.logs.append("hello from the pipeline")
    stop = threading.Event()
    frames = sse_frames(app, stop)
    assert next(frames).startswith(b"event: state")      # current job state first
    assert b"hello from the pipeline" in next(frames)    # then the buffered backlog
    stop.set()
    frames.close()


def test_sse_without_a_runner_yields_only_state(tmp_path: Path) -> None:
    import threading

    from selecta.web.server import sse_frames

    stop = threading.Event()
    frames = list(sse_frames(_app(tmp_path), stop))
    assert len(frames) == 1 and b'"idle"' in frames[0]


SPOTIFY = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"


def _with_runner(tmp_path: Path) -> WebApp:
    from selecta.web.runner import JobRunner

    app = _app(tmp_path)
    app.runner = JobRunner(app.paths, lambda _step: None)
    return app


def _post(app: WebApp, path: str, payload: dict, token: str = TOKEN) -> tuple[int, object]:
    status, _h, body = app.handle(
        "POST",
        path,
        {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {token}"},
        json.dumps(payload).encode(),
    )
    return status, (json.loads(body) if body else None)


def test_starting_a_job_returns_accepted(tmp_path: Path) -> None:
    app = _with_runner(tmp_path)
    status, payload = _post(app, "/api/jobs/ingest", {})
    assert status == 202
    assert isinstance(payload, dict) and payload["step"] == "ingest"
    app.runner.wait(timeout=5)


def test_starting_an_unknown_step_is_400(tmp_path: Path) -> None:
    status, _payload = _post(_with_runner(tmp_path), "/api/jobs/obliterate", {})
    assert status == 400


def test_starting_a_job_while_locked_is_409(tmp_path: Path) -> None:
    from selecta.locking import pipeline_lock

    app = _with_runner(tmp_path)
    with pipeline_lock(app.paths):
        status, payload = _post(app, "/api/jobs/ingest", {})
    assert status == 409
    assert isinstance(payload, dict) and "already in progress" in payload["error"]
    assert "pid" not in payload["error"]


def test_starting_a_job_while_one_runs_here_is_a_plain_409(tmp_path: Path) -> None:
    import threading

    from selecta.web.runner import JobRunner

    release = threading.Event()
    app = _app(tmp_path)
    app.runner = JobRunner(app.paths, lambda _step: release.wait(5) and None)
    first, _ = _post(app, "/api/jobs/run", {})
    second, payload = _post(app, "/api/jobs/run", {})
    release.set()
    app.runner.wait(5)
    assert (first, second) == (202, 409)
    assert payload == {
        "error": "A music check is already in progress. Wait for it to finish, then try again."
    }
    assert app.runner.state().status == "finished"


def test_adding_a_watchlist_source(tmp_path: Path) -> None:
    status, payload = _post(_app(tmp_path), "/api/watchlist", {"source": SPOTIFY, "name": "B"})
    assert status == 201
    assert isinstance(payload, dict) and payload["total"] == 1


def test_adding_a_bad_source_is_400(tmp_path: Path) -> None:
    status, payload = _post(_app(tmp_path), "/api/watchlist", {"source": "bicep - glue"})
    assert status == 400
    assert isinstance(payload, dict) and "error" in payload


def test_malformed_json_body_is_400(tmp_path: Path) -> None:
    app = _app(tmp_path)
    status, _h, _b = app.handle(
        "POST",
        "/api/watchlist",
        {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {TOKEN}"},
        b"{not json",
    )
    assert status == 400


def test_unwatching_a_source(tmp_path: Path) -> None:
    from urllib.parse import quote

    app = _app(tmp_path)
    _post(app, "/api/watchlist", {"source": SPOTIFY, "name": "Bangers"})
    status, _h, body = app.handle(
        "DELETE",
        f"/api/watchlist/{quote(SPOTIFY, safe='')}",
        {"Host": "127.0.0.1:8765", "Authorization": f"Bearer {TOKEN}"},
        b"",
    )
    assert status == 200
    assert json.loads(body)["source"] == SPOTIFY


def test_enqueueing_a_track_goes_through_spotify(tmp_path: Path) -> None:
    from conftest import FakeSpotify, track

    app = _app(tmp_path)
    app.spotify = lambda _secrets: FakeSpotify(search={"Bicep - Glue": track("Glue")})
    status, payload = _post(app, "/api/queue", {"source": "Bicep - Glue"})
    assert status == 201
    assert isinstance(payload, dict) and payload["outcome"] == "queued"
    status, listed = _get(app, "/api/queue")
    assert isinstance(listed, dict) and [w["track"] for w in listed["wanted"]] == ["Artist - Glue"]


def test_enqueueing_without_spotify_is_400(tmp_path: Path) -> None:
    status, payload = _post(_app(tmp_path), "/api/queue", {"source": "Bicep - Glue"})
    assert status == 400 and isinstance(payload, dict) and "SPOTIFY" in payload["error"]


def test_enqueueing_nothing_is_400(tmp_path: Path) -> None:
    status, _payload = _post(_app(tmp_path), "/api/queue", {"source": "   "})
    assert status == 400


def test_server_answers_over_loopback(tmp_path: Path) -> None:
    """Loopback to a server this test started is not external network."""
    import http.client
    import threading

    from selecta.web.server import make_server, new_token

    app = _app(tmp_path)
    app.token = new_token()
    server = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.request("GET", "/api/status")
        response = conn.getresponse()
        assert response.status == 200
        assert "tracks" in json.loads(response.read())
    finally:
        server.shutdown()
        server.server_close()


def test_serve_command_is_registered() -> None:
    from typer.testing import CliRunner

    from selecta.cli import app as cli_app

    result = CliRunner().invoke(cli_app, ["serve", "--help"])
    assert result.exit_code == 0
    assert "127.0.0.1" in result.output


def test_token_is_reused_across_launches(tmp_path: Path) -> None:
    paths = AppPaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d")
    first = load_or_create_token(paths)
    assert load_or_create_token(paths) == first and len(first) >= 32


def test_empty_token_file_is_regenerated(tmp_path: Path) -> None:
    paths = AppPaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d")
    paths.data_dir.mkdir()
    (paths.data_dir / "web-token").write_text("  \n", encoding="utf-8")
    assert len(load_or_create_token(paths)) >= 32


def test_health_needs_no_token(tmp_path: Path) -> None:
    status, body = _get(_app(tmp_path), "/api/health")
    assert status == 200 and body == {"app": APP_NAME, "version": __version__}


@pytest.mark.parametrize("bad", ["abc", "x" * 40 + " y", "a&b" + "c" * 40, "a" * 40 + "\nb"])
def test_corrupt_token_is_regenerated(tmp_path: Path, bad: str) -> None:
    paths = AppPaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d")
    paths.data_dir.mkdir()
    (paths.data_dir / "web-token").write_text(bad, encoding="utf-8")
    token = load_or_create_token(paths)
    assert token != bad and len(token) >= 32
    assert load_or_create_token(paths) == token


def test_valid_token_wins_a_creation_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from selecta.web import server

    paths = AppPaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d")
    paths.data_dir.mkdir()
    winner = "w" * 43
    (paths.data_dir / "web-token").write_text(winner, encoding="utf-8")
    real = server._read_token
    calls = []

    def first_look_misses(path: Path) -> str | None:
        calls.append(path)
        return None if len(calls) == 1 else real(path)

    monkeypatch.setattr(server, "_read_token", first_look_misses)
    assert load_or_create_token(paths) == winner
    assert list(paths.data_dir.iterdir()) == [paths.data_dir / "web-token"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_token_file_is_private_and_retightened(tmp_path: Path) -> None:
    paths = AppPaths(config_dir=tmp_path / "c", data_dir=tmp_path / "d")
    token = load_or_create_token(paths)
    path = paths.data_dir / "web-token"
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    assert load_or_create_token(paths) == token
    assert path.stat().st_mode & 0o777 == 0o600


_SETUP_SECTIONS = [
    "welcome",
    "folder",
    "soulseek",
    "spotify-app",
    "spotify-login",
    "playlist",
    "done",
]


def test_setup_page_is_served_with_every_step(tmp_path: Path) -> None:
    status, hdrs, body = _app(tmp_path).handle("GET", "/setup", {"Host": "127.0.0.1:8765"}, b"")
    assert status == 200
    assert hdrs["Content-Type"].startswith("text/html")
    html = body.decode("utf-8")
    for section in _SETUP_SECTIONS:
        assert f'id="{section}"' in html


def test_static_pages_do_not_hardcode_the_app_name() -> None:
    static = Path(__file__).parent.parent / "src" / "selecta" / "web" / "static"
    for page in ("index.html", "setup.html"):
        assert APP_NAME not in (static / page).read_text(encoding="utf-8").lower(), page


def test_index_redirects_to_setup_when_unconfigured() -> None:
    static = Path(__file__).parent.parent / "src" / "selecta" / "web" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    assert 'fetch("/api/setup")' in html
    assert "if (!s.configured) location.replace(`/setup?token=" in html


def test_setup_page_hidden_attribute_wins_over_button_display() -> None:
    static = Path(__file__).parent.parent / "src" / "selecta" / "web" / "static"
    html = (static / "setup.html").read_text(encoding="utf-8")
    assert re.search(r"\[hidden\]\s*\{\s*display:\s*none\s*!important", html)


@pytest.mark.parametrize(
    "counts, text",
    [
        ({"ready": 312, "wanted": 4}, "312 songs ready · 4 still looking"),
        ({"ready": 1}, "1 song ready"),
        ({}, "No songs yet"),
    ],
)
def test_plain_summary(counts: dict[str, int], text: str) -> None:
    assert plain_summary(counts) == text


def test_status_carries_the_plain_summary(tmp_path: Path) -> None:
    app = _app(tmp_path)
    status, payload = _get(app, "/api/status")
    assert status == 200
    assert payload["summary"] == "No songs yet"  # type: ignore[index]


def test_open_folder_hands_the_path_to_the_opener(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    open_folder(tmp_path, opener=calls.append)
    assert len(calls) == 1
    assert calls[0][-1] == str(tmp_path)


def test_open_folder_endpoint_opens_the_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import selecta.web.server as server

    opened: list[Path] = []
    monkeypatch.setattr(server, "open_folder", lambda p, **_k: opened.append(p))
    status, _payload = _post(_app(tmp_path), "/api/open-folder", {})
    assert status == 200
    assert opened == [tmp_path / "lib"]


def test_open_folder_endpoint_needs_the_token(tmp_path: Path) -> None:
    status, _payload = _post(_app(tmp_path), "/api/open-folder", {}, token="nope")
    assert status == 403


def test_a_login_failure_shows_in_status_and_links_to_setup(tmp_path: Path) -> None:
    from selecta.sync import SoulseekLoginError
    from selecta.web.runner import JobRunner

    def boom(_step: str) -> None:
        raise SoulseekLoginError()

    app = _app(tmp_path)
    app.runner = JobRunner(app.paths, boom)
    app.runner.start("run")
    app.runner.wait(5)
    state = app.runner.state()
    assert state.status == "failed"
    assert state.error == "Soulseek didn't accept your username or password."
    static = Path(__file__).parent.parent / "src" / "selecta" / "web" / "static"
    assert "/setup?step=soulseek" in (static / "index.html").read_text(encoding="utf-8")


def test_status_reports_the_check_interval_in_hours(tmp_path: Path) -> None:
    _status, payload = _get(_app(tmp_path), "/api/status")
    assert payload["interval_hours"] == 6  # type: ignore[index]


def test_setting_the_check_interval_persists_and_keeps_other_settings(tmp_path: Path) -> None:
    from selecta.config import load_settings

    app = _app(tmp_path)
    status, payload = _post(app, "/api/settings/interval", {"hours": 2})
    assert status == 200 and payload == {"hours": 2}
    settings = load_settings(app.paths.config_dir, env={})
    assert settings.schedule.interval_minutes == 120
    assert settings.library.path == tmp_path / "lib"
    _status, after = _get(app, "/api/status")
    assert after["interval_hours"] == 2  # type: ignore[index]


@pytest.mark.parametrize("hours", [0, 25, -3, 2.5, "6", True, None])
def test_a_bad_check_interval_is_400(tmp_path: Path, hours: object) -> None:
    app = _app(tmp_path)
    before = app.paths.settings_file.read_text(encoding="utf-8")
    status, payload = _post(app, "/api/settings/interval", {"hours": hours})
    assert status == 400
    assert payload == {"error": "Pick a number of hours between 1 and 24."}
    assert app.paths.settings_file.read_text(encoding="utf-8") == before


def test_setting_the_check_interval_needs_the_token(tmp_path: Path) -> None:
    status, _payload = _post(_app(tmp_path), "/api/settings/interval", {"hours": 2}, token="no")
    assert status == 403


def test_dashboard_offers_the_check_interval() -> None:
    static = Path(__file__).parent.parent / "src" / "selecta" / "web" / "static"
    page = (static / "index.html").read_text(encoding="utf-8")
    assert "Check for new music every" in page
    assert "/api/settings/interval" in page
    assert 'min="1"' in page and 'max="24"' in page


@pytest.fixture
def no_console_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop basicConfig's console handler: a CLI test may have left one on the
    root logger, bound to a stream its runner has since closed. Where records
    go is the logging config's business; these tests check the server itself
    writes nothing to stderr."""
    root = logging.getLogger()
    kept = [h for h in root.handlers if type(h) is not logging.StreamHandler]
    monkeypatch.setattr(root, "handlers", kept)


def _serve(app: WebApp) -> tuple[object, int]:
    import threading

    from selecta.web.server import make_server

    server = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


@pytest.mark.usefixtures("no_console_handler")
def test_an_unexpected_error_is_a_plain_500_not_a_dropped_connection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """No settings yet: Open music folder hits a ConfigError the route doesn't expect."""
    import http.client

    app = _app(tmp_path)
    app.paths.settings_file.unlink()
    server, port = _serve(app)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/open-folder", body=b"{}",
                     headers={"Authorization": f"Bearer {TOKEN}"})
        response = conn.getresponse()
        assert response.status == 500
        assert json.loads(response.read()) == {
            "error": f"Something went wrong. Close {APP_NAME} and double-click Start again; "
            "if it keeps happening, send a screenshot of this page to whoever gave you "
            f"{APP_NAME}."
        }
    finally:
        server.shutdown()  # type: ignore[attr-defined]
        server.server_close()  # type: ignore[attr-defined]
    assert capsys.readouterr().err == ""
    logged = [r for r in caplog.records if r.exc_info]
    assert logged and "/api/open-folder" in logged[0].getMessage()
    assert TOKEN not in caplog.text


def test_a_tab_closed_mid_stream_is_silent_on_every_os(tmp_path: Path) -> None:
    """Windows reports a closed tab as ConnectionAbortedError (WinError 10053)."""
    from selecta.web.server import _Handler

    class _Gone:
        def write(self, _data: bytes) -> int:
            raise ConnectionAbortedError(10053, "aborted")

        def flush(self) -> None:
            pass

    class _Server:
        app = _app(tmp_path)

    handler = _Handler.__new__(_Handler)
    handler.server = _Server()  # type: ignore[assignment]
    handler.wfile = _Gone()  # type: ignore[assignment]
    handler.send_response = lambda *_a: None  # type: ignore[method-assign]
    handler.send_header = lambda *_a: None  # type: ignore[method-assign]
    handler.end_headers = lambda: None  # type: ignore[method-assign]
    handler._stream(200, {})  # must not raise


@pytest.mark.usefixtures("no_console_handler")
def test_server_errors_go_to_the_log_not_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    from selecta.web.server import make_server

    server = make_server(_app(tmp_path), "127.0.0.1", 0)
    try:
        try:
            raise ConnectionAbortedError(10053, "aborted")
        except ConnectionAbortedError:
            server.handle_error(None, ("127.0.0.1", 1))  # type: ignore[arg-type]
        assert not caplog.records  # a closed tab is not worth a word
        try:
            raise RuntimeError("unexpected")
        except RuntimeError:
            server.handle_error(None, ("127.0.0.1", 1))  # type: ignore[arg-type]
    finally:
        server.server_close()
    assert capsys.readouterr().err == ""
    assert [r.exc_info[0] for r in caplog.records if r.exc_info] == [RuntimeError]


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765"])
def test_our_own_host_is_served(tmp_path: Path, host: str) -> None:
    status, _hdrs, _body = _app(tmp_path).handle("GET", "/api/health", {"Host": host}, b"")
    assert status == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.example:8765"},     # DNS rebinding: a foreign name pointed at us
        {"Host": "evil.example"},
        {"Host": "127.0.0.1:9999"},        # not the port we are bound to
        {"Host": "127.0.0.1"},
        {},                                # no Host at all
    ],
)
def test_a_foreign_host_is_rejected_on_every_route(
    tmp_path: Path, headers: dict[str, str]
) -> None:
    app = _app(tmp_path)
    for method, path in [("GET", "/"), ("GET", "/api/health"), ("GET", "/api/setup"),
                         ("POST", "/api/open-folder")]:
        status, _hdrs, body = app.handle(
            method, path, {**headers, "Authorization": f"Bearer {TOKEN}"}, b"{}"
        )
        assert status == 400, (method, path)
        assert "error" in json.loads(body)


def test_binding_sets_the_port_the_host_check_expects(tmp_path: Path) -> None:
    import http.client

    app = _app(tmp_path)
    server, port = _serve(app)
    try:
        assert app.port == port
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/health", headers={"Host": "evil.example"})
        assert conn.getresponse().status == 400
    finally:
        server.shutdown()  # type: ignore[attr-defined]
        server.server_close()  # type: ignore[attr-defined]


def _setup_page() -> str:
    static = Path(__file__).parent.parent / "src" / "selecta" / "web" / "static"
    return (static / "setup.html").read_text(encoding="utf-8")


def test_setup_page_drops_the_login_when_the_spotify_app_changes() -> None:
    """The page can't be run here; check it acts on the API's login_required."""
    html = _setup_page()
    assert "if (r.login_required) loggedIn = false;" in html
    assert "if (!loggedIn) resetLogin();" in html


def _index_page() -> str:
    static = Path(__file__).parent.parent / "src" / "selecta" / "web" / "static"
    return (static / "index.html").read_text(encoding="utf-8")


def _visible_text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html))


def _block(html: str, start: str) -> str:
    """The source from ``start`` to the end of its statement block."""
    begin = html.index(start)
    return html[begin : html.index("\n};\n", begin)]


def test_setup_checklist_says_to_accept_the_developer_terms() -> None:
    assert "Tick the box to accept Spotify's Developer Terms, then click Save." in _visible_text(
        _setup_page()
    )


def test_asking_for_a_new_soulseek_account_makes_one() -> None:
    """Toggling back to "make me a new account" must make one even when an
    account is already saved; before, the page skipped the request."""
    html = _setup_page()
    toggle = _block(html, '$("ss-toggle").onclick')
    assert "if (!ownAccount) newAccount = true;" in toggle
    assert "} else if (!status.soulseek_user || newAccount) {" in html
    assert 'post("/api/setup/soulseek", { generate: true })' in html


def test_get_my_music_starts_a_fetch_before_opening_the_dashboard() -> None:
    finish = _block(_setup_page(), '$("finish").onclick')
    start = finish.index('call("/api/jobs/run", { method: "POST", body: "{}" })')
    assert start < finish.index("location.href")
    assert "catch" in finish  # a busy (409) or unreachable app must not block the way on


def test_dashboard_errors_are_plain_sentences() -> None:
    html = _index_page()
    assert "request failed" not in html
    assert "This page has expired. Close it and double-click Start again" in html
    assert "Can't reach the app. Check that its window is still open, then try again." in html
    assert "if (res.status === 403) return { ok: false, body, error: EXPIRED() };" in html
