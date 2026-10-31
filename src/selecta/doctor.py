# SPDX-License-Identifier: AGPL-3.0-or-later
"""Environment probes: report what's installed, missing, and how to fix it."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from selecta import APP_NAME
from selecta.config import AppPaths, Secrets, Settings

__all__ = ["CheckResult", "all_required_ok", "run_checks"]


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    required: bool
    detail: str
    fix: str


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
    secrets: Secrets,
    python_version: tuple[int, int] = sys.version_info[:2],
) -> list[CheckResult]:
    """Run every environment check and return the results in display order."""
    from selecta.sync import SldlError, installed_binary_path

    results = [
        CheckResult(
            "python>=3.11", python_version >= (3, 11), required=True,
            detail=f"{python_version[0]}.{python_version[1]}",
            fix="Install Python 3.11+ and recreate the virtualenv.",
        )
    ]

    try:
        sldl_ok = installed_binary_path(paths.bin_dir).exists()
        sldl_fix = f"auto-downloaded by '{APP_NAME} doctor' or the first sync"
    except SldlError as exc:
        sldl_ok, sldl_fix = False, str(exc)
    results.append(
        CheckResult("sockseek binary", sldl_ok, required=False,
                    detail="Soulseek downloader", fix=sldl_fix)
    )

    results.append(
        CheckResult(
            "data dir writable", _writable(paths.data_dir), required=True,
            detail=str(paths.data_dir), fix=f"mkdir -p {paths.data_dir} and fix permissions",
        )
    )
    if settings is not None:
        results.append(
            CheckResult(
                "library writable", _writable(settings.library.path), required=True,
                detail=str(settings.library.path),
                fix=f"mkdir -p {settings.library.path} and fix permissions",
            )
        )

    results.append(
        CheckResult(
            "soulseek creds", bool(secrets.slsk_user and secrets.slsk_pass), required=False,
            detail="needed to download",
            fix=f"set SLSK_USER / SLSK_PASS in {paths.env_file}",
        )
    )
    results.append(
        CheckResult(
            "spotify app", bool(secrets.spotify_client_id and secrets.spotify_client_secret),
            required=False, detail="needed to read playlists",
            fix=f"set SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET in {paths.env_file}",
        )
    )
    results.append(
        CheckResult(
            "spotify login", bool(secrets.spotify_refresh_token), required=False,
            detail="Spotify requires a user login for playlist reads",
            fix=f"run '{APP_NAME} spotify-auth'",
        )
    )
    return results


def all_required_ok(results: list[CheckResult]) -> bool:
    return all(r.ok for r in results if r.required)
