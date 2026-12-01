"""The single background job and its log fan-out."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from selecta.config import AppPaths
from selecta.locking import AlreadyRunning, pipeline_lock
from selecta.web.runner import STEP_NAMES, JobRunner, LogBuffer


def _paths(tmp_path: Path) -> AppPaths:
    return AppPaths(config_dir=tmp_path / "config", data_dir=tmp_path / "data")


def test_log_buffer_replays_backlog_then_streams_live() -> None:
    buf = LogBuffer(capacity=10)
    buf.append("first")
    sub = buf.subscribe()
    buf.append("second")
    assert buf.lines() == ["first", "second"]
    assert sub.get_nowait() == "second"  # only what arrived after subscribing


def test_log_buffer_is_bounded() -> None:
    buf = LogBuffer(capacity=3)
    for i in range(10):
        buf.append(str(i))
    assert buf.lines() == ["7", "8", "9"]


def test_runner_starts_idle(tmp_path: Path) -> None:
    runner = JobRunner(_paths(tmp_path), lambda _step: None)
    assert runner.state().status == "idle"


def test_runner_runs_a_step_and_finishes(tmp_path: Path) -> None:
    done = threading.Event()
    runner = JobRunner(_paths(tmp_path), lambda _step: done.set())
    runner.start("ingest")
    assert done.wait(timeout=5)
    runner.wait(timeout=5)
    assert runner.state().status == "finished"
    assert runner.state().step == "ingest"


def test_runner_records_a_failure(tmp_path: Path) -> None:
    def _boom(_step: str) -> None:
        raise RuntimeError("sync exploded")

    runner = JobRunner(_paths(tmp_path), _boom)
    runner.start("sync")
    runner.wait(timeout=5)
    state = runner.state()
    assert state.status == "failed"
    assert "sync exploded" in (state.error or "")


def test_runner_rejects_an_unknown_step(tmp_path: Path) -> None:
    runner = JobRunner(_paths(tmp_path), lambda _step: None)
    with pytest.raises(ValueError, match="unknown step"):
        runner.start("obliterate")


def test_runner_refuses_when_the_lock_is_held(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    runner = JobRunner(paths, lambda _step: None)
    with pipeline_lock(paths):
        with pytest.raises(AlreadyRunning):
            runner.start("ingest")


def test_runner_releases_the_lock_when_the_job_ends(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    runner = JobRunner(paths, lambda _step: None)
    runner.start("ingest")
    runner.wait(timeout=5)
    with pipeline_lock(paths):  # free again
        pass


def test_pipeline_logs_reach_a_subscriber(tmp_path: Path) -> None:
    """The browser must see the same lines the terminal does."""
    import logging

    from selecta import APP_NAME

    runner = JobRunner(_paths(tmp_path), lambda _step: None)
    logging.getLogger(APP_NAME).info("ingested 3 tracks")
    assert any("ingested 3 tracks" in line for line in runner.logs.lines())


def test_every_named_step_is_known() -> None:
    assert set(STEP_NAMES) == {"run", "sync", "ingest", "dedup"}


def test_try_start_is_atomic_under_concurrent_callers(tmp_path: Path) -> None:
    release = threading.Event()
    calls: list[str] = []

    def slow(step: str) -> None:
        calls.append(step)
        release.wait(5)

    runner = JobRunner(_paths(tmp_path), slow)
    barrier = threading.Barrier(8)
    results: list[bool] = []

    def contend() -> None:
        barrier.wait(5)
        results.append(runner.try_start("run"))

    threads = [threading.Thread(target=contend) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    release.set()
    runner.wait(5)
    assert results.count(True) == 1 and len(results) == 8
    assert calls == ["run"]
    assert runner.state().status == "finished"


def test_starting_while_a_job_runs_is_refused_without_touching_its_state(
    tmp_path: Path,
) -> None:
    release = threading.Event()
    runner = JobRunner(_paths(tmp_path), lambda _step: release.wait(5) and None)
    runner.start("run")
    with pytest.raises(AlreadyRunning):
        runner.start("dedup")
    assert runner.try_start("sync") is False
    assert runner.state().status == "running" and runner.state().step == "run"
    release.set()
    runner.wait(5)
    assert runner.state().status == "finished"


def test_try_start_is_false_when_another_process_holds_the_lock(tmp_path: Path) -> None:
    runner = JobRunner(_paths(tmp_path), lambda _step: None)
    with pipeline_lock(runner._paths):
        assert runner.try_start("run") is False
    assert runner.state().status == "idle"
