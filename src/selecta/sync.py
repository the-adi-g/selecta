# SPDX-License-Identifier: AGPL-3.0-or-later
"""sockseek wrapper: binary provisioning, invocation rendering, sync runs."""

from __future__ import annotations

import csv
import io
import logging
import os
import platform
import subprocess
import tarfile
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.request import urlopen

from selecta.config import Secrets, Settings, WatchlistEntry
from selecta.db import Database, TrackStatus
from selecta.feeds import is_downloadable_source
from selecta.hashing import hash_bytes, hash_file, write_verified
from selecta.library import AUDIO_SUFFIXES

_log = logging.getLogger(__name__)

__all__ = [
    "DownloadResult",
    "Invocation",
    "Platform",
    "SldlError",
    "SourceResult",
    "IndexEntry",
    "SLDL_RELEASE",
    "SyncSummary",
    "default_runner",
    "detect_platform",
    "download_source",
    "ensure_sldl",
    "installed_binary_path",
    "index_filename",
    "parse_index",
    "render_invocation",
    "sldl_asset_name",
    "run_sync",
    "sldl_asset_url",
]

# Pinned binary coordinates — verified against fiso64/sockseek v3.0.5.
SLDL_REPO = "fiso64/sockseek"
SLDL_RELEASE = "v3.0.5"
_RELEASE_BASE = f"https://github.com/{SLDL_REPO}/releases/download"

# sockseek flag names, centralised so a CLI change upstream is a one-line edit
# here. Verified against the sockseek v3.0.5 README (input is positional).
_FLAG_OUTPUT = "--output-dir"
_FLAG_INDEX = "--index-path"
_FLAG_FORMAT = "--pref-format"
_FLAG_MIN_BITRATE = "--min-bitrate"
_FLAG_CONFIG = "--config"
_FLAG_SONG = "--song"
_FLAG_SKIP_MODE_OUTPUT = "--skip-mode-output-dir"
_FLAG_SKIP_MUSIC_DIR = "--skip-music-dir"
_FLAG_SKIP_MODE_MUSIC_DIR = "--skip-mode-music-dir"

# sockseek skips already-downloaded tracks by consulting its own index file by
# default. selecta writes a *separate* index per watchlist source (see
# index_filename), so that index knows nothing about the other playlists — let
# alone about tracks imported by hand — and skip-existing silently never fires:
# every playlist re-downloads music the library already holds. Matching on the
# output dir's *tags* instead consults the real library (which, since downloads
# land straight in it, is the output dir) and survives our renaming, which a
# filename match would not.
#
# The output dir alone is not enough: sockseek's default name-format puts a
# playlist's downloads in `<output-dir>/<playlist name>/`, and that is the
# directory the output-dir skip check scans. Ingest flattens those files up to
# the library root at the end of every run, so by the next run the scanned
# folder is empty again and skip-existing is blind a second time — the same
# wrong-scope bug as the index default, one level down. Naming the library via
# --skip-music-dir scans it whatever the per-job subfolder happens to be. Its
# own mode defaults to `name`, which our "{artist} - {title}" layout would not
# reliably match, so it is set to tag as well.
_SKIP_MODE_BY_TAG = "tag"

# sockseek does NOT read credentials from the environment; it reads them from a
# config file (``username =`` / ``password =``) or from ``--user``/``--pass``
# argv. Argv is forbidden for secrets (golden rule #4 / §12: leaks into shell
# history), so we write them to a throwaway 0600 config file and pass --config.
_CONFIG_KEY_USER = "username"
_CONFIG_KEY_PASS = "password"


class SldlError(RuntimeError):
    """Raised when the sldl binary cannot be provisioned or a sync fails fatally."""


# --- Platform detection + asset URL -------------------------------------


@dataclass(frozen=True)
class Platform:
    """A target platform and the sockseek asset that serves it."""

    key: str  # e.g. "linux-x64"
    binary_name: str  # "sockseek" or "sockseek.exe"
    archive_ext: str  # ".tar.gz" or ".zip"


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

# Real release assets (verified against sockseek v3.0.5). Not every OS/arch the
# host can report has a matching asset — there is no linux-arm64 or win-x86
# build. Keyed (os, arch) -> archive extension; the filename itself embeds the
# release version, so it is derived in sldl_asset_name().
_ARCHIVE_BY_TARGET: dict[tuple[str, str], str] = {
    ("linux", "x64"): ".tar.gz",
    ("linux", "arm"): ".tar.gz",
    ("osx", "x64"): ".tar.gz",
    ("osx", "arm64"): ".tar.gz",
    ("win", "x64"): ".zip",
}


def detect_platform(system: str | None = None, machine: str | None = None) -> Platform:
    """Resolve the current OS/arch to a sockseek :class:`Platform` descriptor."""
    sys_name = (system or platform.system()).lower()
    mach = (machine or platform.machine()).lower()
    os_key = _OS_ALIASES.get(sys_name)
    arch_key = _ARCH_ALIASES.get(mach)
    if os_key is None or arch_key is None:
        raise SldlError(f"Unsupported platform: system={sys_name!r} machine={mach!r}")
    key = f"{os_key}-{arch_key}"
    archive_ext = _ARCHIVE_BY_TARGET.get((os_key, arch_key))
    if archive_ext is None:
        available = ", ".join(sorted(f"{o}-{a}" for o, a in _ARCHIVE_BY_TARGET))
        raise SldlError(
            f"No sockseek release asset for {key!r}. Available: {available}. "
            "(There is no linux-arm64 or win-x86 build upstream.)"
        )
    binary_name = "sockseek.exe" if os_key == "win" else "sockseek"
    return Platform(key=key, binary_name=binary_name, archive_ext=archive_ext)


def sldl_asset_name(target: Platform, release: str = SLDL_RELEASE) -> str:
    """Release asset filename, e.g. ``sockseek_3.0.5_linux-x64.tar.gz``."""
    version = release.removeprefix("v")
    return f"sockseek_{version}_{target.key}{target.archive_ext}"


def sldl_asset_url(target: Platform, release: str = SLDL_RELEASE) -> str:
    """GitHub release download URL for the given platform's asset."""
    return f"{_RELEASE_BASE}/{release}/{sldl_asset_name(target, release)}"


def installed_binary_path(
    bin_dir: Path, release: str = SLDL_RELEASE, target: Platform | None = None
) -> Path:
    """Version-scoped install target, e.g. ``bin/sockseek-v3.0.5``.

    Scoping the filename to the release means a pin bump can never silently
    reuse a stale binary against new flags.
    """
    plat = target or detect_platform()
    suffix = ".exe" if plat.binary_name.endswith(".exe") else ""
    return bin_dir / f"sockseek-{release}{suffix}"


# --- Binary provisioning ------------------------------------------------

Fetcher = Callable[[str], bytes]


def _http_fetch(url: str) -> bytes:  # pragma: no cover - exercised only in real runs
    with urlopen(url) as response:  # noqa: S310 - pinned https GitHub release URL
        data: bytes = response.read()
    return data


def ensure_sldl(
    bin_dir: Path,
    *,
    release: str = SLDL_RELEASE,
    target_platform: Platform | None = None,
    fetch: Fetcher = _http_fetch,
    expected_sha256: str | None = None,
) -> Path:
    """Return the path to the sldl binary, downloading + extracting it if absent.

    Idempotent: if the binary already exists it is returned without a network
    call. When ``expected_sha256`` is given, the downloaded asset is verified.
    """
    plat = target_platform or detect_platform()
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = installed_binary_path(bin_dir, release, plat)
    if target.exists():
        return target

    data = fetch(sldl_asset_url(plat, release))
    if expected_sha256 is not None and hash_bytes(data) != expected_sha256:
        raise SldlError(
            f"sockseek asset checksum mismatch: expected {expected_sha256}, "
            f"got {hash_bytes(data)}"
        )
    _install_binary(data, plat, target)
    target.chmod(0o755)
    _remove_stale_binaries(bin_dir, keep=target)
    return target


def _remove_stale_binaries(bin_dir: Path, *, keep: Path) -> None:
    """Best-effort cleanup of older downloader binaries (pre-rename or old pins)."""
    stale = ["sldl", "sldl.exe", *(p.name for p in bin_dir.glob("sockseek-*"))]
    for name in stale:
        candidate = bin_dir / name
        if candidate != keep:
            candidate.unlink(missing_ok=True)


def _install_binary(data: bytes, target_platform: Platform, target: Path) -> None:
    """Extract the binary from the release archive and write it to ``target``."""
    if target_platform.archive_ext == ".zip":
        with zipfile.ZipFile(io.BytesIO(data)) as zip_archive:
            member = _find_binary_member(zip_archive, target_platform.binary_name)
            write_verified(target, zip_archive.read(member))
        return
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar_archive:
        for tar_member in tar_archive.getmembers():
            if tar_member.isfile() and _basename(tar_member.name) == target_platform.binary_name:
                extracted = tar_archive.extractfile(tar_member)
                if extracted is None:  # pragma: no cover - isfile() rules this out
                    break
                write_verified(target, extracted.read())
                return
    raise SldlError(f"{target_platform.binary_name!r} not found in sockseek release archive")


def _basename(member_name: str) -> str:
    return member_name.rsplit("/", 1)[-1]


def _find_binary_member(archive: zipfile.ZipFile, binary_name: str) -> str:
    for name in archive.namelist():
        if _basename(name) == binary_name:
            return name
    raise SldlError(f"{binary_name!r} not found in sockseek release archive")


# --- Invocation rendering (creds in a 0600 config file, never argv) -----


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
    """Render the sockseek credential config file, or ``None`` if no creds.

    Spotify credentials are included so sockseek can expand playlist inputs;
    the refresh token (from a one-time browser login) keeps that
    non-interactive — Spotify requires user auth for playlist reads now.
    """
    lines: list[str] = []
    if secrets.slsk_user:
        lines.append(f"{_CONFIG_KEY_USER} = {secrets.slsk_user}")
    if secrets.slsk_pass:
        lines.append(f"{_CONFIG_KEY_PASS} = {secrets.slsk_pass}")
    if secrets.spotify_client_id:
        lines.append(f"spotify-id = {secrets.spotify_client_id}")
    if secrets.spotify_client_secret:
        lines.append(f"spotify-secret = {secrets.spotify_client_secret}")
    if secrets.spotify_refresh_token:
        lines.append(f"spotify-refresh = {secrets.spotify_refresh_token}")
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
    raw ``extra_args`` are appended **last** so they have the final word.
    Credentials never enter argv: when present they are rendered into a config
    file (written by the caller to ``config_path`` with 0600 perms) and passed
    via ``--config``. ``config_path`` defaults to ``<index_path>.conf``.
    """
    from selecta.spotify import is_spotify_ref

    sync = settings.sync
    fmt = str(entry.overrides.get("preferred_format", sync.preferred_format))
    min_bitrate = int(entry.overrides.get("min_bitrate_kbps", sync.min_bitrate_kbps))

    argv: list[str] = [
        str(binary),
        entry.source,  # input is positional in sockseek v3
        _FLAG_OUTPUT,
        str(output_dir),
        _FLAG_INDEX,
        str(index_path),
        _FLAG_FORMAT,
        fmt,
        _FLAG_MIN_BITRATE,
        str(min_bitrate),
        _FLAG_SKIP_MODE_OUTPUT,
        _SKIP_MODE_BY_TAG,
        _FLAG_SKIP_MUSIC_DIR,
        str(settings.library.path),
        _FLAG_SKIP_MODE_MUSIC_DIR,
        _SKIP_MODE_BY_TAG,
    ]

    if not is_spotify_ref(entry.source):
        # v3 treats bare strings as ALBUM requests by default; a queue query
        # like "Bicep - Glue" means one track.
        argv.append(_FLAG_SONG)

    config_text = _render_config(secrets)
    resolved_config: Path | None = None
    if config_text is not None:
        resolved_config = config_path or index_path.with_suffix(".conf")
        argv += [_FLAG_CONFIG, str(resolved_config)]

    argv.extend(sync.extra_args)  # highest precedence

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


# --- Index parsing ------------------------------------------------------


@dataclass(frozen=True)
class IndexEntry:
    filepath: str
    artist: str | None
    title: str | None
    album: str | None
    state: str
    succeeded: bool
    is_album: bool = False  # tracktype 1/3: filepath is a folder, not a file


# State values that count as a successful download. sockseek v3 writes numeric
# JobStateOld values: 0 Pending, 1 Done, 2 Failed, 3 AlreadyExists,
# 4 NotFoundLastTime (verified against Sockseek.Core/Common/Enums.cs @ v3.0.5).
# String forms are kept for tolerance of older/foreign index files.
_SUCCESS_STATES = {"1", "3", "downloaded", "completed", "succeeded", "success", "done", "true"}

# States that are explicit failures (2 Failed, 4 NotFoundLastTime). Everything
# else that isn't a success (e.g. 0 Pending) is simply not counted.
_FAILURE_STATES = {"2", "4", "failed", "notfound", "not_found", "error"}

# tracktype values whose filepath is an album folder (1 Album, 3 AlbumAggregate).
_ALBUM_TRACKTYPES = {"1", "3"}

# Tolerant header aliases (verified against sockseek v3.0.5 M3uEditor.cs:
# filepath,artist,album,title,length,tracktype,state,failurereason).
_COL_ALIASES = {
    "filepath": {"filepath", "path", "filename", "file"},
    "artist": {"artist", "albumartist"},
    "title": {"title", "track"},
    "album": {"album"},
    "state": {"state", "status", "success", "result"},
    "tracktype": {"tracktype"},
}


def _pick(row: Mapping[str, str], field_name: str) -> str | None:
    for key, value in row.items():
        if key.strip().lower() in _COL_ALIASES[field_name]:
            stripped = value.strip()
            return stripped or None
    return None


def parse_index(csv_text: str) -> list[IndexEntry]:
    """Parse an sldl ``_index.csv`` into structured, success-flagged entries.

    Treated as sldl's scratch file: tolerant of column-name variants,
    skips rows without a usable filepath.
    """
    entries: list[IndexEntry] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        filepath = _pick(row, "filepath")
        if not filepath:
            continue
        state = (_pick(row, "state") or "").strip()
        tracktype = (_pick(row, "tracktype") or "").strip()
        entries.append(
            IndexEntry(
                filepath=filepath,
                artist=_pick(row, "artist"),
                title=_pick(row, "title"),
                album=_pick(row, "album"),
                state=state,
                succeeded=state.lower() in _SUCCESS_STATES,
                is_album=tracktype in _ALBUM_TRACKTYPES,
            )
        )
    return entries


def index_filename(source: str) -> str:
    """The sldl index file for one watchlist source.

    Keyed by a digest of the source rather than its position in the watchlist:
    a positional name (``_index_0.csv``) is reassigned to a different playlist
    the moment the user reorders watchlist.yaml, and download_source would then
    parse the previous owner's rows and record their tracks as members of the
    new playlist. The digest makes the name follow the source instead.
    """
    return f"_index_{hash_bytes(source.encode('utf-8'))[:16]}.csv"


def _resolve_index_path(raw: str, *, index_path: Path, output_dir: Path) -> Path | None:
    """Resolve an index row's filepath to something that exists on disk.

    sockseek writes paths relative to the index file's directory ("./…"); older
    layouts were relative to the download dir — try both.
    """
    p = Path(raw)
    candidates = [p] if p.is_absolute() else [index_path.parent / p, output_dir / p]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


# --- Sync orchestration -------------------------------------------------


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

    for entry in entries:
        # Poll-only feeds (local .txt lists, spotify:liked/top) never reach
        # sockseek — their tracks are enqueued line-by-line by the poll.
        if not is_downloadable_source(entry.source):
            _log.debug("sync: %s is a poll-only feed, skipping sockseek", entry.source)
            continue
        _log.info("sync: downloading %s via sockseek", entry.source)
        result = _sync_one(
            db,
            entry=entry,
            settings=settings,
            secrets=secrets,
            binary=binary,
            output_dir=output_dir,
            index_path=work_dir / index_filename(entry.source),
            runner=runner,
        )
        summary.per_source.append(result)
        summary.added += result.added
        # A crashed process counts once per source, never per phantom track.
        summary.failed += result.failed + (1 if result.process_failed else 0)
        summary.sources_failed += 1 if result.process_failed else 0

    db.finish_sync_run(run_id, added=summary.added, failed=summary.failed)
    _log.info(
        "sync run #%d finished: %d added, %d failed (%d source(s) errored)",
        run_id, summary.added, summary.failed, summary.sources_failed,
    )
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

    entries = parse_index(index_path.read_text(encoding="utf-8"))
    # One transaction for the whole index: the rows only record files sockseek
    # already wrote, so a rolled-back batch is re-derived on the next run.
    with db.batch():
        added, failed, track_ids = _record_index(
            db, entries, index_path=index_path, output_dir=output_dir, playlist_id=playlist_id
        )
    return DownloadResult(added, failed, returncode, track_ids)


def _record_index(
    db: Database,
    entries: list[IndexEntry],
    *,
    index_path: Path,
    output_dir: Path,
    playlist_id: int | None,
) -> tuple[int, int, list[int]]:
    """Upsert every successfully-downloaded row; return (added, failed, ids)."""
    added = 0
    failed = 0
    track_ids: list[int] = []
    for item in entries:
        if not item.succeeded:
            if item.state.lower() in _FAILURE_STATES:
                failed += 1
            continue
        path = _resolve_index_path(item.filepath, index_path=index_path, output_dir=output_dir)
        if path is None:
            # A Done row whose file is gone is history: ingest already moved it
            # into the library on an earlier run. Nothing to do, nothing failed.
            continue
        # Album rows point at a folder — ingest every audio file inside it.
        files = (
            sorted(f for f in path.rglob("*") if f.suffix.lower() in AUDIO_SUFFIXES)
            if path.is_dir()
            else [path]
        )
        if not files:
            continue
        for file in files:
            if file.stat().st_size == 0:
                # sockseek reported Done but wrote nothing (a peer dropped
                # mid-transfer). Registering the husk buys a row that fails
                # analysis on every subsequent run, forever.
                _log.warning("skipping empty download %s", file)
                failed += 1
                continue
            track_id = db.upsert_track(
                content_hash=hash_file(file),
                filepath=str(file),
                title=item.title or None,
                artist=item.artist,
                album=item.album,
                format=file.suffix.lstrip(".").lower() or None,
                status=TrackStatus.DOWNLOADED,
            )
            if playlist_id is not None:
                db.add_membership(playlist_id, track_id)
            added += 1
            track_ids.append(track_id)
    return added, failed, track_ids
