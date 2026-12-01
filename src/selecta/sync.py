# SPDX-License-Identifier: AGPL-3.0-or-later
"""sockseek: binary provisioning and the one download run per sync.

selecta decides *what* to download; sockseek only finds and fetches it. Each
run hands sockseek a CSV of exactly the wanted tracks — artist, title, album
and Spotify's length — never a playlist URL, so sockseek has nothing to
expand and nothing to second-guess. Its index reports every row back keyed by
the query values selecta wrote, which maps each result onto the ledger row
that asked for it.
"""

from __future__ import annotations

import codecs
import csv
import io
import logging
import os
import platform
import re
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.request import urlopen

from selecta.catalog import normalize_track_key
from selecta.config import ACCEPTED_FORMATS, Secrets, Settings
from selecta.db import Database, Track
from selecta.hashing import hash_bytes, hash_file, write_verified
from selecta.library import LOSSLESS_FORMATS, bitrate_kbps

_log = logging.getLogger(__name__)

__all__ = [
    "DownloadSummary",
    "IndexEntry",
    "Invocation",
    "Platform",
    "SLDL_RELEASE",
    "LOGIN_FAILURE_MARKERS",
    "SldlError",
    "SoulseekLoginError",
    "OPEN_FILE_TARGET",
    "default_runner",
    "raise_open_file_limit",
    "detect_platform",
    "download_wanted",
    "ensure_sldl",
    "installed_binary_path",
    "parse_index",
    "render_invocation",
    "sldl_asset_name",
    "sldl_asset_url",
    "write_request_csv",
]

# Pinned binary coordinates — verified against fiso64/sockseek v3.0.5.
SLDL_REPO = "fiso64/sockseek"
SLDL_RELEASE = "v3.0.5"
_RELEASE_BASE = f"https://github.com/{SLDL_REPO}/releases/download"

# sockseek flag names, centralised so a CLI change upstream is a one-line edit
# here. Verified against the sockseek v3.0.5 README (input is positional).
_FLAG_INPUT_TYPE = "--input-type"
_FLAG_OUTPUT = "--output-dir"
_FLAG_INDEX = "--index-path"
_FLAG_FORMAT = "--format"
_FLAG_PREF_FORMAT = "--pref-format"
_FLAG_MIN_BITRATE = "--min-bitrate"
_FLAG_PREF_MIN_BITRATE = "--pref-min-bitrate"
_FLAG_LENGTH_TOL = "--length-tol"
_FLAG_CONFIG = "--config"

# sockseek does NOT read credentials from the environment; it reads them from a
# config file (``username =`` / ``password =``) or from ``--user``/``--pass``
# argv. Argv is forbidden for secrets (golden rule #4 / §12: leaks into shell
# history), so we write them to a throwaway 0600 config file and pass --config.
_CONFIG_KEY_USER = "username"
_CONFIG_KEY_PASS = "password"


class SldlError(RuntimeError):
    """Raised when the sldl binary cannot be provisioned or a sync fails fatally."""


class SoulseekLoginError(SldlError):
    """Soulseek rejected the stored username or password."""

    def __init__(self) -> None:
        super().__init__("Soulseek didn't accept your username or password.")


# Soulseek.NET reports a refused login as LoginRejectedException with a reason
# such as INVALIDPASS. Not confirmed against a live failure (see commit message).
LOGIN_FAILURE_MARKERS: tuple[str, ...] = (
    "LoginRejectedException",
    "INVALIDPASS",
    "INVALIDUSERNAME",
)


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

    Only the Soulseek login: sockseek never talks to Spotify any more.
    """
    lines: list[str] = []
    if secrets.slsk_user:
        lines.append(f"{_CONFIG_KEY_USER} = {secrets.slsk_user}")
    if secrets.slsk_pass:
        lines.append(f"{_CONFIG_KEY_PASS} = {secrets.slsk_pass}")
    return "\n".join(lines) + "\n" if lines else None


def render_invocation(
    *,
    binary: Path,
    request_csv: Path,
    settings: Settings,
    secrets: Secrets,
    output_dir: Path,
    index_path: Path,
) -> Invocation:
    """Build the sockseek argv (+ credential config) for one download run.

    The user's raw ``extra_args`` are appended **last** so they have the final
    word. Credentials never enter argv: they go into a config file (written by
    the caller with 0600 perms) passed via ``--config``.
    """
    sync = settings.sync
    argv: list[str] = [
        str(binary),
        str(request_csv),  # input is positional in sockseek v3
        _FLAG_INPUT_TYPE,
        "csv",
        _FLAG_OUTPUT,
        str(output_dir),
        _FLAG_INDEX,
        str(index_path),
        # Required, not preferred: every accepted format holds tags, so the
        # Spotify metadata can always be written back into the file.
        _FLAG_FORMAT,
        ",".join(ACCEPTED_FORMATS),
        _FLAG_PREF_FORMAT,
        sync.preferred_format,
        # sockseek still accepts files whose bitrate the peer didn't advertise
        # (--strict-conditions would discard every standard-client share), so
        # the floor is enforced again on the actual file after download.
        _FLAG_MIN_BITRATE,
        str(sync.min_bitrate_kbps),
        _FLAG_PREF_MIN_BITRATE,
        str(sync.min_bitrate_kbps),
        _FLAG_LENGTH_TOL,
        str(sync.length_tolerance_s),
    ]

    config_text = _render_config(secrets)
    config_path: Path | None = None
    if config_text is not None:
        config_path = index_path.with_suffix(".conf")
        argv += [_FLAG_CONFIG, str(config_path)]

    argv.extend(sync.extra_args)  # highest precedence

    return Invocation(
        argv=argv,
        index_path=index_path,
        output_dir=output_dir,
        config_text=config_text,
        config_path=config_path,
    )


def _write_credential_config(invocation: Invocation) -> None:
    """Write the credential config with 0600 perms, never momentarily readable."""
    if invocation.config_text is None or invocation.config_path is None:
        return
    invocation.config_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(invocation.config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(invocation.config_text)


def _remove_credential_config(invocation: Invocation) -> None:
    if invocation.config_path is not None:
        invocation.config_path.unlink(missing_ok=True)


# --- The request CSV ----------------------------------------------------

# Column names sockseek's CSV extractor recognises on its own. Note there is no
# id column: "id"/"uri" are read as a YouTube id and would hijack the search.
_CSV_HEADER = ("Artist", "Title", "Album", "Length")


def _row_key(artist: str | None, title: str | None) -> str:
    return normalize_track_key(artist, title)


def write_request_csv(path: Path, tracks: list[Track]) -> dict[str, Track]:
    """Write one CSV row per track; return the index-row key -> track map.

    The search uses the primary artist (a long collaborator list hurts
    Soulseek matching) and Spotify's length in whole seconds, which sockseek
    enforces within ``length_tolerance_s``. Two tracks with the same key would
    be indistinguishable in the index, so the second waits for the next run.
    """
    by_key: dict[str, Track] = {}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_CSV_HEADER)
        for track in tracks:
            key = _row_key(track.artist, track.title)
            if key in by_key:
                continue
            by_key[key] = track
            length = round(track.duration_ms / 1000) if track.duration_ms else ""
            writer.writerow((track.artist, track.title, track.album or "", length))
    return by_key


# --- Index parsing ------------------------------------------------------


@dataclass(frozen=True)
class IndexEntry:
    filepath: str
    artist: str | None
    title: str | None
    state: str
    succeeded: bool
    failure_reason: str | None = None


# sockseek v3 writes numeric JobStateOld values: 0 Pending, 1 Done, 2 Failed,
# 3 AlreadyExists, 4 NotFoundLastTime (Sockseek.Core/Common/Enums.cs @ v3.0.5).
_SUCCESS_STATES = {"1", "3"}

# JobFailureReason, for a readable "why not" in `status`.
_FAILURE_REASONS = {
    "1": "invalid search string",
    "2": "out of download retries",
    "4": "all downloads failed",
    "5": "other error",
    "6": "extraction failed",
    "7": "cancelled",
    "8": "child jobs failed",
    "9": "no search results",
    "10": "no matching results",
}

# Header aliases (verified against sockseek v3.0.5 M3uEditor.cs:
# filepath,artist,album,title,length,tracktype,state,failurereason).
_COL_ALIASES = {
    "filepath": {"filepath", "path"},
    "artist": {"artist"},
    "title": {"title"},
    "state": {"state"},
    "failurereason": {"failurereason"},
}


def _pick(row: Mapping[str, str], field_name: str) -> str | None:
    for key, value in row.items():
        if key is not None and key.strip().lower() in _COL_ALIASES[field_name]:
            stripped = (value or "").strip()
            return stripped or None
    return None


def parse_index(csv_text: str) -> list[IndexEntry]:
    """Parse a sockseek ``_index.csv`` into structured, success-flagged entries."""
    entries: list[IndexEntry] = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        state = _pick(row, "state") or ""
        reason = _pick(row, "failurereason")
        entries.append(
            IndexEntry(
                filepath=_pick(row, "filepath") or "",
                artist=_pick(row, "artist"),
                title=_pick(row, "title"),
                state=state,
                succeeded=state in _SUCCESS_STATES,
                failure_reason=_FAILURE_REASONS.get(reason or ""),
            )
        )
    return entries


def _resolve_index_path(raw: str, *, index_path: Path, output_dir: Path) -> Path | None:
    """Resolve an index row's filepath (relative to the index, or the output dir)."""
    if not raw:
        return None
    p = Path(raw)
    candidates = [p] if p.is_absolute() else [index_path.parent / p, output_dir / p]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


# --- The download run ---------------------------------------------------


@dataclass
class DownloadSummary:
    downloaded: int = 0
    missed: int = 0
    duplicates: int = 0  # delivered bytes another track already owns
    process_rc: int = 0
    track_ids: list[int] = field(default_factory=list)


# Descriptors sockseek may hold open. macOS starts terminal and launchd
# processes at a soft limit of 256; sockseek talks to many peers at once
# (more under --desperate) and ran out mid-run, dying with "Too many open
# files" while writing its index. 10240 is macOS's per-process OPEN_MAX, so it
# is accepted there and is ample on Linux.
OPEN_FILE_TARGET = 10240


def raise_open_file_limit(
    target: int = OPEN_FILE_TARGET,
    *,
    getter: Callable[[], tuple[int, int]] | None = None,
    setter: Callable[[tuple[int, int]], None] | None = None,
    infinity: int | None = None,
) -> int | None:
    """Lift this process's soft open-file limit toward ``target``; children inherit it.

    Never lowers the limit and never exceeds the hard limit. Returns the soft
    limit now in force, or ``None`` where the platform has no rlimits (Windows).
    A refusal from the OS is logged and tolerated: sockseek then runs as before.
    """
    if getter is None or setter is None or infinity is None:
        # An explicit platform check (not try/import) so mypy, which checks
        # each platform separately, sees `resource` is never touched on Windows.
        if sys.platform == "win32":
            return None
        import resource

        getter = getter or (lambda: resource.getrlimit(resource.RLIMIT_NOFILE))
        setter = setter or (lambda lim: resource.setrlimit(resource.RLIMIT_NOFILE, lim))
        infinity = resource.RLIM_INFINITY if infinity is None else infinity
    soft, hard = getter()
    wanted = target if hard == infinity else min(target, hard)
    if soft != infinity and soft < wanted:
        try:
            setter((wanted, hard))
        except (ValueError, OSError) as exc:
            _log.warning("could not raise the open-file limit to %d: %s", wanted, exc)
            return soft
        _log.debug("open-file limit raised from %d to %d", soft, wanted)
        return wanted
    return soft


# Line endings sockseek uses: \n, \r\n, and a bare \r for progress redraws.
_LINE_END = re.compile(r"\r\n|\r|\n")
_READ_CHUNK = 64 * 1024


def _echo(text: str) -> None:
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except (OSError, UnicodeError, AttributeError):
        pass  # no console, or it can't show this text: keep draining


def default_runner(argv: list[str], *, cwd: Path | None = None) -> int:
    """Default sockseek runner. Inherits the ambient environment, with the
    open-file limit raised first (see :data:`OPEN_FILE_TARGET`).

    Output is echoed exactly as received, a chunk at a time, so a bare \\r
    still redraws sockseek's progress line in place; complete lines are
    scanned for :data:`LOGIN_FAILURE_MARKERS`.
    """
    raise_open_file_limit()
    login_failed = False
    proc = subprocess.Popen(  # noqa: S603 - argv is built from config, not a shell
        argv,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,  # unbuffered: each read returns what the child has written so far
    )
    assert proc.stdout is not None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    partial = ""
    try:
        while True:
            chunk = proc.stdout.read(_READ_CHUNK)
            text = decoder.decode(chunk or b"", final=not chunk)
            if text:
                _echo(text)
                *lines, partial = _LINE_END.split(partial + text)
                if any(marker in line for line in lines for marker in LOGIN_FAILURE_MARKERS):
                    login_failed = True
            if not chunk:
                break
        if any(marker in partial for marker in LOGIN_FAILURE_MARKERS):
            login_failed = True  # the last line had no line ending
        returncode = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    if login_failed and returncode != 0:
        raise SoulseekLoginError
    return returncode


def download_wanted(
    db: Database,
    tracks: list[Track],
    *,
    settings: Settings,
    secrets: Secrets,
    binary: Path,
    staging_dir: Path,
    work_dir: Path,
    runner: Callable[..., int] = default_runner,
) -> DownloadSummary:
    """One sockseek run for ``tracks``; record what each row got.

    A delivered file is registered as ``downloaded`` (it is placed and tagged
    by ingest). A row sockseek could not satisfy stays ``wanted`` with its
    attempt counted and the reason noted; it is retried next run. The index is
    started fresh every run: selecta, not sockseek, remembers what is done.
    """
    summary = DownloadSummary()
    if not tracks:
        return summary
    staging_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    request_csv = work_dir / "_request.csv"
    index_path = work_dir / "_download_index.csv"
    index_path.unlink(missing_ok=True)
    by_key = write_request_csv(request_csv, tracks)

    invocation = render_invocation(
        binary=binary,
        request_csv=request_csv,
        settings=settings,
        secrets=secrets,
        output_dir=staging_dir,
        index_path=index_path,
    )
    _log.info("downloading %d track(s) via sockseek", len(by_key))
    try:
        _write_credential_config(invocation)
        summary.process_rc = runner(invocation.argv, cwd=staging_dir)
    except OSError as exc:
        raise SldlError(f"failed to launch sockseek: {exc}") from exc
    finally:
        _remove_credential_config(invocation)
    if summary.process_rc != 0:
        _log.warning("sockseek exited %d; recording partial results", summary.process_rc)

    entries = parse_index(index_path.read_text(encoding="utf-8")) if index_path.exists() else []
    answered: set[int] = set()
    for entry in entries:
        track = by_key.get(_row_key(entry.artist, entry.title))
        if track is None or track.id in answered:
            continue
        answered.add(track.id)
        _record_entry(
            db, track, entry, index_path, staging_dir, summary,
            min_kbps=settings.sync.min_bitrate_kbps,
        )

    unanswered = "not attempted" if summary.process_rc == 0 else (
        f"sockseek exited {summary.process_rc}"
    )
    for track in by_key.values():
        if track.id not in answered:
            db.record_attempt(track.id, unanswered)
            summary.missed += 1
    return summary


def _record_entry(
    db: Database,
    track: Track,
    entry: IndexEntry,
    index_path: Path,
    staging_dir: Path,
    summary: DownloadSummary,
    *,
    min_kbps: int,
) -> None:
    path = (
        _resolve_index_path(entry.filepath, index_path=index_path, output_dir=staging_dir)
        if entry.succeeded
        else None
    )
    if path is None or path.stat().st_size == 0:
        # A 0-byte "success" is a peer that dropped mid-transfer.
        note = entry.failure_reason or ("empty file" if path is not None else "not found")
        if path is not None:
            path.unlink(missing_ok=True)
        db.record_attempt(track.id, note)
        summary.missed += 1
        return
    fmt = path.suffix.lstrip(".").lower() or None
    if fmt not in LOSSLESS_FORMATS:
        kbps = bitrate_kbps(path)
        if kbps is None or kbps < min_kbps:
            _log.warning("rejecting %s: %s kbps is under the %d kbps floor", track.label,
                         kbps or "unknown", min_kbps)
            path.unlink(missing_ok=True)
            db.record_attempt(track.id, f"only {kbps or '?'} kbps (need {min_kbps})")
            summary.missed += 1
            return
    content_hash = hash_file(path)
    if not db.record_download(track.id, filepath=str(path), content_hash=content_hash,
                              format=fmt):
        owner = db.owner_of_hash(content_hash)
        _log.info("%s is byte-identical to %s; keeping one copy", track.label,
                  owner.label if owner else "another track")
        path.unlink(missing_ok=True)
        if owner is not None:
            db.reassign_memberships(from_track=track.id, to_track=owner.id)
            db.delete_track(track.id)
        summary.duplicates += 1
        return
    summary.downloaded += 1
    summary.track_ids.append(track.id)
