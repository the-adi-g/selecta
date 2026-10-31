# SPDX-License-Identifier: AGPL-3.0-or-later
"""The library: place downloaded files, keep the ledger true to disk, dedup.

Only files selecta downloaded are ever touched. Anything else in the library
folder is not in the ledger, so ingest never moves it, dedup never weighs it,
and prune never deletes it — ingest only steps around it when picking a name.
"""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from selecta.catalog import normalize_track_key
from selecta.config import Settings
from selecta.db import Database, EventKind, Track, TrackStatus
from selecta.hashing import hash_file
from selecta.tag import TagError, TagValues, write_tags

_log = logging.getLogger(__name__)

__all__ = [
    "DedupResult",
    "INCOMING_DIRNAME",
    "IngestSummary",
    "LOSSLESS_FORMATS",
    "bitrate_kbps",
    "ReconcileResult",
    "dedup",
    "ingest_tracks",
    "prune_empty_dirs",
    "quality_rank",
    "reconcile",
    "render_relative_path",
    "staging_dir",
]

# Where sockseek downloads land before ingest tags and places them. Inside the
# library so the final move is a rename on the same filesystem; dot-prefixed
# so music players skip it.
INCOMING_DIRNAME = ".incoming"

LOSSLESS_FORMATS = frozenset({"flac"})

# Characters illegal/awkward in a path segment (tokens are sanitized, not the
# template, so an intentional "/" in name_format still creates subdirs).
_PATH_SEPARATORS = re.compile(r"\s*[\\/]\s*")
_ILLEGAL_TOKEN_CHARS = re.compile(r'[:*?"<>|\x00-\x1f]')
_WS = re.compile(r"\s+")


def staging_dir(settings: Settings) -> Path:
    return settings.library.path / INCOMING_DIRNAME


# --- Naming -------------------------------------------------------------


class _DefaultDict(dict[str, str]):
    """Format mapping that yields '' for any missing token."""

    def __missing__(self, key: str) -> str:
        return ""


def _sanitize_token(value: str | None) -> str:
    # A "/" inside a name is a list separator ("AC/DC", "A/B" collabs), never a
    # directory, so it becomes ", " instead of vanishing or nesting folders.
    listed = _PATH_SEPARATORS.sub(", ", value or "")
    cleaned = _ILLEGAL_TOKEN_CHARS.sub("", listed)
    return _WS.sub(" ", cleaned).strip().strip(",").strip().rstrip(".")


def render_relative_path(name_format: str, track: Track) -> Path:
    """Render ``name_format`` for a track into a relative path (no extension)."""
    tokens = _DefaultDict(
        artist=_sanitize_token(track.artists),
        title=_sanitize_token(track.title),
        album=_sanitize_token(track.album),
    )
    rendered = name_format.format_map(tokens).strip().strip("/")
    # Collapse separator artefacts from empty tokens (e.g. " - " with no album).
    rendered = re.sub(r"^\s*-\s*|\s*-\s*$", "", rendered).strip()
    return Path(rendered or "unknown")


def _free_path(target: Path) -> Path:
    """``target`` if free, else the same name with a ``(2)``/``(3)`` suffix.

    The name may be held by a file selecta does not own — it is never
    overwritten, only stepped around.
    """
    if not target.exists():
        return target
    stem, suffix, parent = target.stem, target.suffix, target.parent
    n = 2
    while (candidate := parent / f"{stem} ({n}){suffix}").exists():
        n += 1
    return candidate


# --- Ingest -------------------------------------------------------------


@dataclass
class IngestSummary:
    placed: int = 0
    failed: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)


Tagger = Callable[[Path, TagValues], None]


def ingest_tracks(
    db: Database, settings: Settings, *, tagger: Tagger = write_tags
) -> IngestSummary:
    """Tag every ``downloaded`` file with its Spotify metadata and place it.

    Resumable: a run stopped mid-download leaves rows ``downloaded`` with their
    files in the staging folder, and this picks them up. A file that vanished
    before ingest got to it is wanted again.
    """
    summary = IngestSummary()
    root = settings.library.path
    for track in db.tracks_by_status(TrackStatus.DOWNLOADED):
        src = Path(track.filepath or "")
        if not track.filepath or not src.is_file():
            db.requeue(track.id, "downloaded file disappeared before ingest")
            continue
        try:
            tagger(
                src,
                TagValues(
                    artist=track.artists, title=track.title, album=track.album,
                    isrc=track.isrc, spotify_id=track.spotify_id,
                ),
            )
            base = root / render_relative_path(settings.library.name_format, track)
            # Append the extension as a string: with_suffix would truncate a
            # name that contains dots ("Mr. Saxobeat").
            target = base.with_name(base.name + src.suffix.lower())
            if target.resolve() != src.resolve():
                target = _free_path(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(target))
        except (TagError, OSError, ValueError) as exc:
            _log.error("ingest failed for %s (%s): %s", track.label, src, exc)
            summary.failed += 1
            summary.failures.append((track.label, str(exc)))
            continue
        # Tagging rewrote the bytes, so the hash is taken from the placed file.
        db.mark_ready(track.id, filepath=str(target), content_hash=hash_file(target))
        _log.debug("placed %s -> %s", track.label, target)
        summary.placed += 1
    incoming = staging_dir(settings)
    if incoming.is_dir():
        prune_empty_dirs(incoming)
    return summary


def prune_empty_dirs(root: Path) -> None:
    """Remove empty directories under (and including) ``root``, deepest first."""
    for directory in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass  # not empty
    try:
        root.rmdir()
    except OSError:
        pass


# --- Reconcile ----------------------------------------------------------


@dataclass
class ReconcileResult:
    requeued: list[int] = field(default_factory=list)
    forgotten: list[int] = field(default_factory=list)


def reconcile(db: Database) -> ReconcileResult:
    """Bring the ledger in line with disk for files that went missing.

    A missing file whose track a playlist (or a manual request) still wants is
    downloaded again — selecta maintains what it downloaded. One nothing wants
    any more is forgotten.
    """
    result = ReconcileResult()
    for track in db.tracks_by_status(TrackStatus.READY):
        if track.filepath and Path(track.filepath).exists():
            continue
        if db.is_wanted_by_anyone(track.id):
            _log.info("%s is missing from %s; wanting it again", track.label, track.filepath)
            db.requeue(track.id, "file went missing")
            result.requeued.append(track.id)
        else:
            _log.info("forgetting %s: file gone and no playlist wants it", track.label)
            db.record_event(
                EventKind.TRACK_FORGOTTEN, track_id=track.id, title=track.title,
                artist=track.artists, detail=track.filepath,
            )
            db.delete_track(track.id)
            result.forgotten.append(track.id)
    db.conn.commit()
    return result


# --- Dedup --------------------------------------------------------------


def quality_rank(
    fmt: str | None, *, bitrate_kbps: int | None = None, size: int = 0
) -> tuple[int, int, int]:
    """Sortable quality: (is_lossless, bitrate, size). Larger is better."""
    lossless = 1 if (fmt or "").lower() in LOSSLESS_FORMATS else 0
    return (lossless, bitrate_kbps or 0, size)


def bitrate_kbps(path: Path) -> int | None:
    """The file's audio bitrate as read by mutagen, or None if unreadable."""
    try:
        import mutagen

        audio = mutagen.File(path)
    except Exception:
        return None
    rate = getattr(getattr(audio, "info", None), "bitrate", None)
    return rate // 1000 if isinstance(rate, int) and rate > 0 else None


def _track_quality(track: Track) -> tuple[int, int, int]:
    path = Path(track.filepath or "")
    if not track.filepath or not path.exists():
        # A row without its file must never out-rank a playable copy.
        return (-1, -1, -1)
    return quality_rank(track.format, bitrate_kbps=bitrate_kbps(path), size=path.stat().st_size)


@dataclass
class DedupResult:
    kept: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    files_deleted: list[str] = field(default_factory=list)


def dedup(db: Database) -> DedupResult:
    """Collapse ready tracks that are the same recording: same ISRC or artist+title.

    The catalog already refuses to want a recording twice, so this only fires
    when Spotify itself disagrees — a single and its album cut with different
    ids and ISRCs that only artist+title links. The best copy (lossless >
    bitrate > size) is kept; the loser's file is deleted and its playlist
    memberships move to the keeper.
    """
    result = DedupResult()
    groups: dict[str, list[Track]] = {}
    isrc_group: dict[str, str] = {}  # ISRC -> group key: same recording, any spelling
    for track in db.tracks_by_status(TrackStatus.READY):
        key = normalize_track_key(track.artist, track.title)
        if track.isrc:
            key = isrc_group.setdefault(track.isrc, key)
        groups.setdefault(key, []).append(track)

    for tracks in groups.values():
        keeper = max(tracks, key=_track_quality)
        result.kept.append(keeper.id)
        for track in tracks:
            if track.id != keeper.id:
                _remove_duplicate(db, track, keeper, result)
    return result


def _remove_duplicate(db: Database, track: Track, keeper: Track, result: DedupResult) -> None:
    path = Path(track.filepath or "")
    keeper_path = Path(keeper.filepath or "").resolve()
    if track.filepath and path.exists() and path.resolve() != keeper_path:
        _log.info("dedup: deleting %s, keeping %s", path, keeper.filepath)
        path.unlink()
        result.files_deleted.append(str(path))
    db.reassign_memberships(from_track=track.id, to_track=keeper.id)
    db.fill_isrc(keeper.id, track.isrc)
    if track.manual:
        db.set_manual(keeper.id)
    db.record_event(
        EventKind.TRACK_REPLACED,
        track_id=keeper.id,
        title=track.title,
        artist=track.artists,
        detail=f"kept #{keeper.id} ({keeper.format or '?'}), "
        f"removed {track.format or '?'} {track.filepath}",
    )
    db.delete_track(track.id)
    result.removed.append(track.id)
