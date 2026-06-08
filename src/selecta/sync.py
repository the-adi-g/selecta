# SPDX-License-Identifier: AGPL-3.0-or-later
"""sldl (Soulseek downloader) wrapper: auto-download, invocation, ingestion.

This module wraps the external ``sldl`` tool (PRD §5.3). sldl is **only ever
invoked as a subprocess** — never imported — to keep its copyleft license at
arm's length (golden rule #5).

Three responsibilities:

* :func:`ensure_sldl` — fetch the pinned release binary into ``bin/`` and
  verify it. Network access goes through an injectable :data:`Fetcher`.
* :func:`render_invocation` — turn config + secrets + a source into an argv and
  a separate env. Credentials ride in ``env``, **never argv** (PRD §12).
* :func:`run_sync` — run sldl per watchlist source, parse its ``_index.csv``,
  and upsert tracks + playlist membership + a ``sync_runs`` row. The
  subprocess runner is injectable so tests never touch the network.

.. note::
   The sldl repo/release/asset names and CLI flags below are **pinned guesses**
   that must be verified against the upstream release (see README/THIRD_PARTY).
   They are centralised here so a rename or flag change is a one-line edit.
"""

from __future__ import annotations

import csv
import io
import platform as _platform
import subprocess
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.request import urlopen

from selecta.config import Secrets, Settings, WatchlistEntry
from selecta.db import Database, TrackStatus
from selecta.hashing import hash_bytes, hash_file

__all__ = [
    "Invocation",
    "Platform",
    "SldlError",
    "SourceResult",
    "SyncSummary",
    "detect_platform",
    "download_source",
    "ensure_sldl",
    "parse_index",
    "render_invocation",
    "run_sync",
    "sldl_asset_url",
]

# --------------------------------------------------------------------------- #
# Pinned binary coordinates (§5.3) — VERIFY against upstream before release.
# --------------------------------------------------------------------------- #
SLDL_REPO = "fiso64/slsk-batchdl"
SLDL_RELEASE = "v2.4.7"
_RELEASE_BASE = f"https://github.com/{SLDL_REPO}/releases/download"

# sldl flag names, centralised so a CLI change upstream is a one-line edit here.
_FLAG_INPUT = "--input"
_FLAG_PATH = "--path"
_FLAG_INDEX = "--index-path"
_FLAG_FORMAT = "--pref-format"
_FLAG_MIN_BITRATE = "--min-bitrate"

# Credential env var names sldl is expected to honour (kept out of argv, §12).
_ENV_USER = "SLSK_USER"
_ENV_PASS = "SLSK_PASS"


class SldlError(RuntimeError):
    """Raised when the sldl binary cannot be provisioned or a sync fails fatally."""


# --------------------------------------------------------------------------- #
# Platform detection + asset URL
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Platform:
    """A target platform and the sldl asset that serves it."""

    key: str  # e.g. "linux-x64"
    binary_name: str  # "sldl" or "sldl.exe"
    asset_name: str  # e.g. "sldl_linux-x64.zip"


_ARCH_ALIASES = {
    "x86_64": "x64",
    "amd64": "x64",
    "aarch64": "arm64",
    "arm64": "arm64",
}
_OS_ALIASES = {
    "linux": "linux",
    "darwin": "osx",
    "windows": "win",
}


def detect_platform(system: str | None = None, machine: str | None = None) -> Platform:
    """Resolve the current OS/arch to an sldl :class:`Platform` descriptor."""
    sys_name = (system or _platform.system()).lower()
    mach = (machine or _platform.machine()).lower()
    os_key = _OS_ALIASES.get(sys_name)
    arch_key = _ARCH_ALIASES.get(mach)
    if os_key is None or arch_key is None:
        raise SldlError(f"Unsupported platform: system={sys_name!r} machine={mach!r}")
    key = f"{os_key}-{arch_key}"
    is_windows = os_key == "win"
    binary_name = "sldl.exe" if is_windows else "sldl"
    asset_name = f"sldl_{key}.zip"
    return Platform(key=key, binary_name=binary_name, asset_name=asset_name)


def sldl_asset_url(platform: Platform, release: str = SLDL_RELEASE) -> str:
    """GitHub release download URL for the given platform's asset."""
    return f"{_RELEASE_BASE}/{release}/{platform.asset_name}"


# --------------------------------------------------------------------------- #
# Binary provisioning
# --------------------------------------------------------------------------- #

Fetcher = Callable[[str], bytes]


def _http_fetch(url: str) -> bytes:  # pragma: no cover - exercised only in real runs
    with urlopen(url) as response:  # noqa: S310 - pinned https GitHub release URL
        data: bytes = response.read()
    return data


def ensure_sldl(
    bin_dir: Path,
    *,
    release: str = SLDL_RELEASE,
    platform: Platform | None = None,
    fetch: Fetcher = _http_fetch,
    expected_sha256: str | None = None,
) -> Path:
    """Return the path to the sldl binary, downloading + extracting it if absent.

    Idempotent: if the binary already exists it is returned without a network
    call. When ``expected_sha256`` is given, the downloaded asset is verified.
    """
    plat = platform or detect_platform()
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / plat.binary_name
    if target.exists():
        return target

    data = fetch(sldl_asset_url(plat, release))
    if expected_sha256 is not None:
        actual = hash_bytes(data)
        if actual != expected_sha256:
            raise SldlError(
                f"sldl asset checksum mismatch: expected {expected_sha256}, got {actual}"
            )
    _install_binary(data, plat, target)
    target.chmod(0o755)
    return target


def _install_binary(data: bytes, platform: Platform, target: Path) -> None:
    """Write the binary to ``target``, extracting it from a zip asset if needed."""
    if platform.asset_name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            member = _find_binary_member(archive, platform.binary_name)
            target.write_bytes(archive.read(member))
    else:
        target.write_bytes(data)


def _find_binary_member(archive: zipfile.ZipFile, binary_name: str) -> str:
    for name in archive.namelist():
        if name.rsplit("/", 1)[-1] == binary_name:
            return name
    raise SldlError(f"{binary_name!r} not found in sldl release archive")


# --------------------------------------------------------------------------- #
# Invocation rendering (creds in env, never argv)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Invocation:
    argv: list[str]
    env: dict[str, str]
    index_path: Path
    output_dir: Path


def render_invocation(
    *,
    binary: Path,
    entry: WatchlistEntry,
    settings: Settings,
    secrets: Secrets,
    output_dir: Path,
    index_path: Path,
) -> Invocation:
    """Build the sldl argv + env for one watchlist source.

    Per-source ``overrides`` win over global ``sync`` settings, and the user's
    raw ``extra_args`` are appended **last** so they have the final word (§4.1).
    Credentials are placed in ``env`` only.
    """
    sync = settings.sync
    fmt = str(entry.overrides.get("preferred_format", sync.preferred_format))
    min_bitrate = int(entry.overrides.get("min_bitrate_kbps", sync.min_bitrate_kbps))

    argv: list[str] = [
        str(binary),
        _FLAG_INPUT,
        entry.source,
        _FLAG_PATH,
        str(output_dir),
        _FLAG_INDEX,
        str(index_path),
        _FLAG_FORMAT,
        fmt,
        _FLAG_MIN_BITRATE,
        str(min_bitrate),
    ]
    argv.extend(sync.extra_args)  # highest precedence (§4.1)

    env: dict[str, str] = {}
    if secrets.slsk_user:
        env[_ENV_USER] = secrets.slsk_user
    if secrets.slsk_pass:
        env[_ENV_PASS] = secrets.slsk_pass

    return Invocation(argv=argv, env=env, index_path=index_path, output_dir=output_dir)


# --------------------------------------------------------------------------- #
# Index parsing
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class IndexEntry:
    filepath: str
    artist: str | None
    title: str | None
    album: str | None
    state: str
    succeeded: bool


# State strings (lower-cased) that count as a successful download.
_SUCCESS_STATES = {"downloaded", "completed", "succeeded", "success", "done", "1", "true"}

# Tolerant header aliases — sldl's exact column names must be VERIFIED.
_COL_ALIASES = {
    "filepath": {"filepath", "path", "filename", "file"},
    "artist": {"artist", "albumartist"},
    "title": {"title", "track"},
    "album": {"album"},
    "state": {"state", "status", "success", "result"},
}


def _pick(row: Mapping[str, str], field_name: str) -> str | None:
    for key, value in row.items():
        if key.strip().lower() in _COL_ALIASES[field_name]:
            stripped = value.strip()
            return stripped or None
    return None


def parse_index(csv_text: str) -> list[IndexEntry]:
    """Parse an sldl ``_index.csv`` into structured, success-flagged entries.

    Treated as sldl's scratch file (PRD §6): tolerant of column-name variants,
    skips rows without a usable filepath.
    """
    entries: list[IndexEntry] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        filepath = _pick(row, "filepath")
        if not filepath:
            continue
        state = (_pick(row, "state") or "").strip()
        entries.append(
            IndexEntry(
                filepath=filepath,
                artist=_pick(row, "artist"),
                title=_pick(row, "title"),
                album=_pick(row, "album"),
                state=state,
                succeeded=state.lower() in _SUCCESS_STATES,
            )
        )
    return entries


# --------------------------------------------------------------------------- #
# Sync orchestration
# --------------------------------------------------------------------------- #


@dataclass
class SourceResult:
    source: str
    added: int = 0
    failed: int = 0
    track_ids: list[int] = field(default_factory=list)


@dataclass
class SyncSummary:
    run_id: int
    added: int
    failed: int
    per_source: list[SourceResult] = field(default_factory=list)


def _default_runner(argv: list[str], *, env: Mapping[str, str], cwd: Path | None = None) -> int:
    """Default sldl runner. ``env`` is layered over the inherited environment."""
    import os

    completed = subprocess.run(  # noqa: S603 - argv is built from config, not a shell
        argv,
        env={**os.environ, **env},
        cwd=cwd,
        check=False,
    )
    return completed.returncode


def run_sync(
    db: Database,
    *,
    settings: Settings,
    entries: list[WatchlistEntry],
    secrets: Secrets,
    binary: Path,
    output_dir: Path,
    work_dir: Path | None = None,
    runner: Callable[..., int] = _default_runner,
) -> SyncSummary:
    """Run sldl for each watchlist source and ingest the results into the DB.

    Returns a :class:`SyncSummary`. Failures of individual sources are recorded,
    not fatal — the run continues and the totals reflect what happened.
    """
    work_dir = work_dir or output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    run_id = db.start_sync_run()
    summary = SyncSummary(run_id=run_id, added=0, failed=0)

    for i, entry in enumerate(entries):
        result = _sync_one(
            db,
            entry=entry,
            settings=settings,
            secrets=secrets,
            binary=binary,
            output_dir=output_dir,
            index_path=work_dir / f"_index_{i}.csv",
            runner=runner,
        )
        summary.per_source.append(result)
        summary.added += result.added
        summary.failed += result.failed

    db.finish_sync_run(run_id, added=summary.added, failed=summary.failed)
    return summary


def _sync_one(
    db: Database,
    *,
    entry: WatchlistEntry,
    settings: Settings,
    secrets: Secrets,
    binary: Path,
    output_dir: Path,
    index_path: Path,
    runner: Callable[..., int],
) -> SourceResult:
    result = SourceResult(source=entry.source)
    playlist_id = db.upsert_playlist(entry.source, entry.name)
    added, failed, track_ids = download_source(
        db,
        entry=entry,
        settings=settings,
        secrets=secrets,
        binary=binary,
        output_dir=output_dir,
        index_path=index_path,
        runner=runner,
        playlist_id=playlist_id,
    )
    result.added, result.failed, result.track_ids = added, failed, track_ids
    db.mark_playlist_synced(playlist_id)
    return result


def download_source(
    db: Database,
    *,
    entry: WatchlistEntry,
    settings: Settings,
    secrets: Secrets,
    binary: Path,
    output_dir: Path,
    index_path: Path,
    runner: Callable[..., int],
    playlist_id: int | None = None,
) -> tuple[int, int, list[int]]:
    """Run sldl for one source and upsert the successfully downloaded tracks.

    Shared by watchlist sync and the v0.2 queue drain. Returns
    ``(added, failed, track_ids)``. When ``playlist_id`` is given, each new
    track is also recorded as a member of that playlist.
    """
    invocation = render_invocation(
        binary=binary,
        entry=entry,
        settings=settings,
        secrets=secrets,
        output_dir=output_dir,
        index_path=index_path,
    )

    added = 0
    failed = 0
    track_ids: list[int] = []

    try:
        returncode = runner(invocation.argv, env=invocation.env, cwd=output_dir)
    except OSError as exc:
        raise SldlError(f"failed to launch sldl: {exc}") from exc
    if returncode != 0:
        # A non-zero exit may still have partial results in the index; parse what
        # we can and count the rest as failures.
        failed += 1

    if not index_path.exists():
        return added, failed, track_ids

    for item in parse_index(index_path.read_text(encoding="utf-8")):
        if not item.succeeded:
            failed += 1
            continue
        path = Path(item.filepath)
        if not path.is_absolute():
            path = output_dir / path
        if not path.exists():
            failed += 1
            continue
        track_id = db.upsert_track(
            content_hash=hash_file(path),
            filepath=str(path),
            title=item.title,
            artist=item.artist,
            album=item.album,
            format=path.suffix.lstrip(".").lower() or None,
            status=TrackStatus.DOWNLOADED,
        )
        if playlist_id is not None:
            db.add_membership(playlist_id, track_id)
        added += 1
        track_ids.append(track_id)

    return added, failed, track_ids
