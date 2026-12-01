"""The pipeline lock: one run at a time, across processes."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

from selecta.cli import app
from selecta.config import AppPaths
from selecta.locking import AlreadyRunning, pipeline_lock

runner = CliRunner()


def _paths(tmp_path: Path) -> AppPaths:
    return AppPaths(config_dir=tmp_path / "config", data_dir=tmp_path / "data")


def test_lock_is_acquired_and_released(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with pipeline_lock(paths):
        pass
    with pipeline_lock(paths):  # released, so re-entry succeeds
        pass


def test_second_acquisition_reports_the_holding_pid(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with pipeline_lock(paths):
        with pytest.raises(AlreadyRunning) as excinfo:
            with pipeline_lock(paths):
                pass
    assert excinfo.value.pid == os.getpid()


def test_lock_frees_when_the_holding_process_dies(tmp_path: Path) -> None:
    """flock is released by the OS, so a crashed run never strands the lock."""
    paths = _paths(tmp_path)
    paths.data_dir.mkdir(parents=True)
    script = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(Path("src").resolve())!r})
        from pathlib import Path
        from selecta.config import AppPaths
        from selecta.locking import pipeline_lock
        paths = AppPaths(config_dir=Path({str(tmp_path / "config")!r}),
                         data_dir=Path({str(tmp_path / "data")!r}))
        with pipeline_lock(paths):
            raise SystemExit(9)   # die while holding it
    """)
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True)
    assert proc.returncode == 9
    with pipeline_lock(paths):  # the dead process's lock is gone
        pass


def test_cli_refuses_to_run_while_locked(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.yaml").write_text(
        f"library:\n  path: {tmp_path / 'lib'}\n", encoding="utf-8"
    )
    paths = AppPaths(config_dir=config_dir, data_dir=tmp_path / "data")
    with pipeline_lock(paths):
        result = runner.invoke(
            app,
            ["--config", str(config_dir), "--data", str(tmp_path / "data"), "dedup"],
        )
    assert result.exit_code == 1
    assert "already in progress" in result.output


def test_windows_lock_byte_does_not_overlap_the_pid(tmp_path: Path) -> None:
    """msvcrt byte-range locks are mandatory, so the locked byte must lie
    well away from where the pid is written (offset 0)."""
    from selecta.locking import _win_try_lock, _win_unlock

    calls: list[tuple[int, int, int]] = []

    class FakeMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append((os.lseek(fd, 0, os.SEEK_CUR), mode, nbytes))

    path = tmp_path / "lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        assert _win_try_lock(fd, FakeMsvcrt) is True
        _win_unlock(fd, FakeMsvcrt)
    finally:
        os.close(fd)
    pid_len = len(str(2**22))  # generous upper bound for a pid's text
    assert len(calls) == 2
    for offset, _mode, nbytes in calls:
        assert offset >= pid_len
        assert nbytes == 1
