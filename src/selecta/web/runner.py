# SPDX-License-Identifier: AGPL-3.0-or-later
"""One pipeline job at a time, plus the log stream the browser subscribes to."""

from __future__ import annotations

import logging
import os
import queue
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from selecta import APP_NAME
from selecta.config import AppPaths
from selecta.locking import AlreadyRunning, pipeline_lock

__all__ = ["STEP_NAMES", "JobRunner", "JobState", "LogBuffer"]

STEP_NAMES: tuple[str, ...] = ("run", "sync", "ingest", "dedup")

# An hour-long sync writes a line per track and the browser only ever shows a
# tail, so the buffer is bounded rather than left to grow for the process life.
_LOG_CAPACITY = 2000


@dataclass(frozen=True)
class JobState:
    status: str  # idle | running | finished | failed
    step: str | None = None
    error: str | None = None


class LogBuffer:
    """A bounded ring of log lines, fanned out to live subscribers."""

    def __init__(self, capacity: int = _LOG_CAPACITY) -> None:
        self._lines: deque[str] = deque(maxlen=capacity)
        self._subscribers: list[queue.SimpleQueue[str]] = []
        self._lock = threading.Lock()

    def append(self, line: str) -> None:
        with self._lock:
            self._lines.append(line)
            subscribers = list(self._subscribers)
        # Deliver outside the lock: a slow subscriber must not stall the
        # pipeline thread that is producing the lines.
        for sub in subscribers:
            sub.put(line)

    def lines(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def subscribe(self) -> queue.SimpleQueue[str]:
        sub: queue.SimpleQueue[str] = queue.SimpleQueue()
        with self._lock:
            self._subscribers.append(sub)
        return sub

    def unsubscribe(self, sub: queue.SimpleQueue[str]) -> None:
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)


class _BufferHandler(logging.Handler):
    """Mirrors the app logger into a LogBuffer — the records the terminal shows."""

    def __init__(self, buffer: LogBuffer) -> None:
        super().__init__()
        self._buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._buffer.append(self.format(record))
        except Exception:  # pragma: no cover - a logging handler must never raise
            self.handleError(record)


class JobRunner:
    """Runs at most one pipeline step at a time, in a background thread.

    ``runner`` is injected so tests never touch the real pipeline; production
    passes a callable that dispatches to :mod:`selecta.pipeline`.
    """

    def __init__(self, paths: AppPaths, runner: Callable[[str], None]) -> None:
        self._paths = paths
        self._runner = runner
        self._state = JobState(status="idle")
        self._lock = threading.Lock()
        # Serialises check-then-start, so a click and a timer tick can't both
        # pass the check and have the loser overwrite the state with "failed".
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.logs = LogBuffer()
        self._attach_logging()

    def _attach_logging(self) -> None:
        handler = _BufferHandler(self.logs)
        handler.setFormatter(
            logging.Formatter(f"%(asctime)s {APP_NAME} %(levelname)s %(message)s")
        )
        app_logger = logging.getLogger(APP_NAME)
        # A log pane that shows nothing is worse than no log pane, and whether
        # INFO is enabled depends on a basicConfig call the web server does not
        # own. Raise the floor to INFO without capping it, so --verbose still
        # gets DEBUG through.
        if app_logger.getEffectiveLevel() > logging.INFO:
            app_logger.setLevel(logging.INFO)
        app_logger.addHandler(handler)

    def state(self) -> JobState:
        with self._lock:
            return self._state

    def _set(self, state: JobState) -> None:
        with self._lock:
            self._state = state

    def start(self, step: str) -> None:
        """Begin ``step``. Raises AlreadyRunning if a job is already running here
        or another process holds the pipeline lock."""
        if step not in STEP_NAMES:
            raise ValueError(f"unknown step: {step!r}")
        with self._start_lock:
            if self.state().status == "running":
                raise AlreadyRunning(os.getpid())
            # Probe the lock on the caller's thread so the HTTP layer can answer
            # 409 synchronously, rather than reporting success and failing later
            # somewhere the browser would never see it.
            with pipeline_lock(self._paths):
                pass
            self._set(JobState(status="running", step=step))
            thread = threading.Thread(target=self._run, args=(step,), daemon=True)
            self._thread = thread
            thread.start()

    def try_start(self, step: str) -> bool:
        """Begin ``step`` unless a run is already going (here or elsewhere).

        Atomic: of two concurrent callers, exactly one gets True.
        """
        try:
            self.start(step)
        except AlreadyRunning:
            return False
        return True

    def _run(self, step: str) -> None:
        try:
            with pipeline_lock(self._paths):
                self._runner(step)
        except Exception as exc:  # noqa: BLE001 - surfaced to the browser as state
            self._set(JobState(status="failed", step=step, error=str(exc)))
            return
        self._set(JobState(status="finished", step=step))

    def wait(self, timeout: float | None = None) -> None:
        """Block until the current job ends. For tests and for shutdown."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
