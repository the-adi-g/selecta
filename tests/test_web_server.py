"""HTTP layer: routing, auth, and payload shapes."""

from __future__ import annotations

import json
from pathlib import Path

from selecta.config import AppPaths
from selecta.db import Database
from selecta.web.server import WebApp, build_status

TOKEN = "test-token"


def _app(tmp_path: Path) -> WebApp:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    paths = AppPaths(config_dir=config_dir, data_dir=tmp_path / "data")
    return WebApp(paths=paths, token=TOKEN)


def _get(app: WebApp, path: str, **headers: str) -> tuple[int, object]:
    status, _hdrs, body = app.handle("GET", path, {"Host": "127.0.0.1:8765", **headers}, b"")
    return status, (json.loads(body) if body else None)


def test_status_reports_counts(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    db.upsert_track(content_hash="h1", filepath="/a.flac", artist="Bicep", title="Glue")
    payload = build_status(db)
    assert payload["tracks"]["downloaded"] == 1
    assert "queue" in payload and "last_sync" in payload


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
        "POST", "/api/jobs/scan", {"Host": "127.0.0.1:8765"}, b"{}"
    )
    assert status == 403


def test_write_with_a_wrong_token_is_rejected(tmp_path: Path) -> None:
    app = _app(tmp_path)
    status, _hdrs, _body = app.handle(
        "POST",
        "/api/jobs/scan",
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
    assert isinstance(payload, dict) and payload["pending"] == []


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
