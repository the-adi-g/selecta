# SPDX-License-Identifier: AGPL-3.0-or-later
"""One pipeline run at a time, enforced across processes."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from selecta.config import AppPaths

__all__ = ["AlreadyRunning", "pipeline_lock"]

LOCK_FILENAME = "pipeline.lock"


class AlreadyRunning(RuntimeError):
    """Raised when another process already holds the pipeline lock."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        super().__init__(f"a run is already in progress (pid {pid})")


def _read_pid(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


@contextmanager
def pipeline_lock(paths: AppPaths) -> Iterator[None]:
    """Hold an exclusive, cross-process lock for the duration of the block.

    Two concurrent runs mean two downloaders writing into one library and two
    writers on one SQLite file, so the pipeline is single-flight by
    construction rather than by convention.

    Uses ``flock``, which the kernel releases when the holding process dies — a
    crashed run therefore never strands the lock, which is the failure mode
    that makes a plain "does the lockfile exist" check unusable.

    Raises :class:`AlreadyRunning`, carrying the holder's pid, if it is taken.
    """
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = paths.data_dir / LOCK_FILENAME
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Read the pid *after* failing to lock: the holder wrote it before
            # doing any work, so it is there to be read.
            raise AlreadyRunning(_read_pid(lock_path)) from None
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()
