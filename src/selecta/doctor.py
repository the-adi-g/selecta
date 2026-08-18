# SPDX-License-Identifier: AGPL-3.0-or-later
"""Environment diagnostics for ``selecta doctor`` (PRD §8).

Probes the things the pipeline needs — external tools, native libraries, and
write access — and reports OK/missing with the exact fix for each. Probes are
injectable so the checks themselves are unit-testable without mutating the host.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

from selecta import APP_NAME
from selecta.config import AppPaths, Settings

__all__ = ["CheckResult", "run_checks", "all_required_ok"]

Which = Callable[[str], str | None]
HasModule = Callable[[str], bool]


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    required: bool
    detail: str
    fix: str


def _has_module(name: str) -> bool:
    try:
        return find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _pkg_hint() -> str:
    return "brew install" if os.uname().sysname == "Darwin" else "sudo apt install"


def _writable(path: Path) -> bool:
    """True if ``path`` (or its nearest existing parent) can be written to."""
    probe = path
    while not probe.exists():
        if probe.parent == probe:
            return False
        probe = probe.parent
    return os.access(probe, os.W_OK)


def run_checks(
    paths: AppPaths,
    settings: Settings | None = None,
    *,
    which: Which = shutil.which,
    has_module: HasModule = _has_module,
    env: Mapping[str, str] | None = None,
    python_version: tuple[int, int] = sys.version_info[:2],
) -> list[CheckResult]:
    """Run every environment check and return the results in display order."""
    env = os.environ if env is None else env
    pkg = _pkg_hint()
    results: list[CheckResult] = []

    py_ok = python_version >= (3, 11)
    results.append(
        CheckResult(
            "python>=3.11",
            py_ok,
            required=True,
            detail=f"{python_version[0]}.{python_version[1]}",
            fix="Install Python 3.11+ and recreate the virtualenv.",
        )
    )

    ffmpeg_ok = which("ffmpeg") is not None
    results.append(
        CheckResult(
            "ffmpeg", ffmpeg_ok, required=True, detail="audio decode + wav→flac",
            fix=f"{pkg} ffmpeg",
        )
    )

    keyfinder_ok = which("keyfinder-cli") is not None
    # keyfinder-cli is not in the Ubuntu/Debian repos; point at the upstream
    # build (or the Essentia fallback) rather than a package that doesn't exist.
    keyfinder_fix = (
        "brew install keyfinder-cli"
        if pkg.startswith("brew")
        else "build github.com/evanpurkhiser/keyfinder-cli, or set analysis.key_backend: essentia"
    )
    results.append(
        CheckResult(
            "keyfinder-cli", keyfinder_ok, required=False,
            detail="key detection (falls back to Essentia)", fix=keyfinder_fix,
        )
    )

    from selecta.sync import SldlError, installed_binary_path

    try:
        sldl_ok = installed_binary_path(paths.bin_dir).exists()
        sldl_fix = f"auto-downloaded by '{APP_NAME} doctor' or the first sync"
    except SldlError as exc:
        sldl_ok = False
        sldl_fix = str(exc)
    results.append(
        CheckResult(
            "sockseek binary", sldl_ok, required=False,
            detail="Soulseek downloader (sldl)", fix=sldl_fix,
        )
    )

    essentia_ok = has_module("essentia")
    results.append(
        CheckResult(
            "essentia", essentia_ok, required=False, detail="analysis engine (needed for analyze)",
            fix="pip install 'selecta[analysis]'",
        )
    )

    data_ok = _writable(paths.data_dir)
    results.append(
        CheckResult(
            "data dir writable", data_ok, required=True, detail=str(paths.data_dir),
            fix=f"mkdir -p {paths.data_dir} and fix permissions",
        )
    )

    if settings is not None:
        lib_ok = _writable(settings.library.path)
        results.append(
            CheckResult(
                "library writable", lib_ok, required=True, detail=str(settings.library.path),
                fix=f"mkdir -p {settings.library.path} and fix permissions",
            )
        )

    creds_ok = bool(env.get("SLSK_USER") and env.get("SLSK_PASS"))
    results.append(
        CheckResult(
            "soulseek creds", creds_ok, required=False, detail="needed for sync",
            fix=f"set SLSK_USER / SLSK_PASS in {paths.env_file}",
        )
    )

    return results


def all_required_ok(results: list[CheckResult]) -> bool:
    return all(r.ok for r in results if r.required)
