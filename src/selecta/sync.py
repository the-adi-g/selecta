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
   The sldl repo/release/asset names and CLI flags below were verified against
   the upstream ``fiso64/sockseek`` ``v2.6.0`` release (the project was renamed
   slsk-batchdl → sldl → sockseek). They are centralised here so a future rename
   or flag change is a one-line edit.
"""

from __future__ import annotations

import csv
import io
import logging
import os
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

_log = logging.getLogger(__name__)

__all__ = [
    "DownloadResult",
    "Invocation",
    "Platform",
    "SldlError",
    "SourceResult",
    "SyncSummary",
    "default_runner",
    "detect_platform",
    "download_source",
    "ensure_sldl",
    "parse_index",
    "render_invocation",
    "run_sync",
    "sldl_asset_url",
]

# --------------------------------------------------------------------------- #
# Pinned binary coordinates (§5.3) — verified against fiso64/sockseek v2.6.0.
# --------------------------------------------------------------------------- #
SLDL_REPO = "fiso64/sockseek"
SLDL_RELEASE = "v2.6.0"
_RELEASE_BASE = f"https://github.com/{SLDL_REPO}/releases/download"

# sldl flag names, centralised so a CLI change upstream is a one-line edit here.
# Verified against the sockseek v2.6.0 README CLI reference.
_FLAG_INPUT = "--input"
_FLAG_PATH = "--path"
_FLAG_INDEX = "--index-path"
_FLAG_FORMAT = "--pref-format"
_FLAG_MIN_BITRATE = "--min-bitrate"
_FLAG_CONFIG = "--config"

# sockseek does NOT read credentials from the environment; it reads them from a
# config file (``username =`` / ``password =``) or from ``--user``/``--pass``
# argv. Argv is forbidden for secrets (golden rule #4 / §12: leaks into shell
# history), so we write them to a throwaway 0600 config file and pass --config.
_CONFIG_KEY_USER = "username"
_CONFIG_KEY_PASS = "password"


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
    "armv7l": "arm",
    "armv6l": "arm",
    "arm": "arm",
}
_OS_ALIASES = {
    "linux": "linux",
    "darwin": "osx",
    "windows": "win",
}

# Real release assets (verified against sockseek v2.6.0). Not every OS/arch the
# host can report has a matching asset — there is no linux-arm64 build, and the
# Windows build is x86-only (it runs fine on x64 Windows). Keyed (os, arch).
_ASSET_BY_TARGET: dict[tuple[str, str], str] = {
    ("linux", "x64"): "sldl_linux-x64.zip",
    ("linux", "arm"): "sldl_linux-arm.zip",
    ("osx", "x64"): "sldl_osx-x64.zip",
    ("osx", "arm64"): "sldl_osx-arm64.zip",
    ("win", "x86"): "sldl_win-x86.zip",
    ("win", "x64"): "sldl_win-x86.zip",  # x86 build runs on x64 Windows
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
    asset_name = _ASSET_BY_TARGET.get((os_key, arch_key))
    if asset_name is None:
        available = ", ".join(sorted({a for a in _ASSET_BY_TARGET.values()}))
        raise SldlError(
            f"No sockseek release asset for {key!r}. Available: {available}. "
            "(There is no 64-bit Linux ARM build upstream.)"
        )
    binary_name = "sldl.exe" if os_key == "win" else "sldl"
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
# Invocation rendering (creds in a 0600 config file, never argv)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Invocation:
    argv: list[str]
    index_path: Path
    output_dir: Path
    # Credential config-file content (``username``/``password`` ini lines) to be
    # written to ``config_path`` with 0600 perms before running, then deleted.
    # Both are ``None`` when no credentials are configured.
    config_text: str | None = None
    config_path: Path | None = None


def _render_config(secrets: Secrets) -> str | None:
    """Render the sockseek credential config file, or ``None`` if no creds."""
    lines: list[str] = []
    if secrets.slsk_user:
        lines.append(f"{_CONFIG_KEY_USER} = {secrets.slsk_user}")
    if secrets.slsk_pass:
        lines.append(f"{_CONFIG_KEY_PASS} = {secrets.slsk_pass}")
    return "\n".join(lines) + "\n" if lines else None


def render_invocation(
    *,
    binary: Path,
    entry: WatchlistEntry,
    settings: Settings,
    secrets: Secrets,
    output_dir: Path,
    index_path: Path,
    config_path: Path | None = None,
) -> Invocation:
    """Build the sldl argv (+ credential config) for one watchlist source.

    Per-source ``overrides`` win over global ``sync`` settings, and the user's
    raw ``extra_args`` are appended **last** so they have the final word (§4.1).
    Credentials never enter argv: when present they are rendered into a config
    file (written by the caller to ``config_path`` with 0600 perms) and passed
    via ``--config``. ``config_path`` defaults to ``<index_path>.conf``.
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

    config_text = _render_config(secrets)
    resolved_config: Path | None = None
    if config_text is not None:
        resolved_config = config_path or index_path.with_suffix(".conf")
        argv += [_FLAG_CONFIG, str(resolved_config)]

    argv.extend(sync.extra_args)  # highest precedence (§4.1)

    return Invocation(
        argv=argv,
        index_path=index_path,
        output_dir=output_dir,
        config_text=config_text,
        config_path=resolved_config,
    )


def _write_credential_config(invocation: Invocation) -> None:
    """Write the credential config to disk with 0600 perms, if any.

    Opened with ``O_CREAT|0600`` so the secrets are never momentarily readable
    by other users (golden rule #4 / §12).
    """
    if invocation.config_text is None or invocation.config_path is None:
        return
    invocation.config_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(invocation.config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(invocation.config_text)


def _remove_credential_config(invocation: Invocation) -> None:
    """Delete the throwaway credential config so secrets don't linger on disk."""
    if invocation.config_path is not None:
        invocation.config_path.unlink(missing_ok=True)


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
    process_failed: bool = False
    track_ids: list[int] = field(default_factory=list)


@dataclass
class SyncSummary:
    run_id: int
    added: int
    failed: int
    sources_failed: int = 0
    per_source: list[SourceResult] = field(default_factory=list)


@dataclass(frozen=True)
class DownloadResult:
    """Outcome of one sldl invocation: track counts plus the process exit code."""

    added: int = 0
    failed_tracks: int = 0
    process_rc: int = 0
    track_ids: list[int] = field(default_factory=list)


def default_runner(argv: list[str], *, cwd: Path | None = None) -> int:
    """Default sldl runner. Inherits the ambient environment unchanged."""
    completed = subprocess.run(  # noqa: S603 - argv is built from config, not a shell
        argv,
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
    runner: Callable[..., int] = default_runner,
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
        # A crashed process counts once per source, never per phantom track.
        summary.failed += result.failed + (1 if result.process_failed else 0)
        summary.sources_failed += 1 if result.process_failed else 0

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
    outcome = download_source(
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
    result.added = outcome.added
    result.failed = outcome.failed_tracks
    result.process_failed = outcome.process_rc != 0
    result.track_ids = outcome.track_ids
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
) -> DownloadResult:
    """Run sldl for one source and upsert the successfully downloaded tracks.

    Shared by watchlist sync and the queue drain. When ``playlist_id`` is
    given, each new track is also recorded as a member of that playlist. A
    non-zero exit is reported via ``process_rc`` (partial results are still
    parsed from the index), separate from per-track failures.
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
        _write_credential_config(invocation)
        returncode = runner(invocation.argv, cwd=output_dir)
    except OSError as exc:
        raise SldlError(f"failed to launch sldl: {exc}") from exc
    finally:
        _remove_credential_config(invocation)
    if returncode != 0:
        # A non-zero exit may still have partial results in the index; parse
        # what we can and report the crash separately via process_rc.
        _log.warning("sldl exited %d for %r; parsing partial index", returncode, entry.source)

    if not index_path.exists():
        return DownloadResult(added, failed, returncode, track_ids)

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

    return DownloadResult(added, failed, returncode, track_ids)
