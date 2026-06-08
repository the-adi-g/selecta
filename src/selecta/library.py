# SPDX-License-Identifier: AGPL-3.0-or-later
"""Library ingestion and deduplication (PRD §4 [library], §10 Phase 4).

Responsibilities:

* **Ingest** a downloaded file into the canonical library: optionally transcode
  ``.wav`` → FLAC (``.wav`` has no tag container), lay it out per
  ``name_format``, and compute its content hash.
* **Deduplicate** by content hash (inherent — the DB enforces it) and by a
  normalized ``artist + title`` key, keeping the preferred copy
  (lossless > higher bitrate).

ffmpeg is the only heavy/native dependency here; it is invoked as a subprocess
and injectable so the core test suite never needs it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from selecta.config import Settings
from selecta.db import Database, Track, TrackStatus
from selecta.hashing import hash_file

__all__ = [
    "DedupResult",
    "Ingested",
    "IngestSummary",
    "TrackMeta",
    "Transcoder",
    "dedup",
    "ingest_path",
    "ingest_tracks",
    "normalize_track_key",
    "quality_rank",
    "read_metadata",
    "render_relative_path",
]

# Formats that carry full audio resolution; ranked above any lossy encode.
LOSSLESS_FORMATS = frozenset({"flac", "wav", "aiff", "aif", "alac"})

# Characters illegal/awkward in a path segment (we sanitize tokens, not the
# template, so an intentional "/" in name_format can still create subdirs).
_ILLEGAL_TOKEN_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WS = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


# --------------------------------------------------------------------------- #
# Metadata
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TrackMeta:
    artist: str | None = None
    title: str | None = None
    album: str | None = None
    format: str | None = None
    bitrate_kbps: int | None = None


def read_metadata(path: Path) -> TrackMeta:
    """Read tags via mutagen, falling back to an ``Artist - Title`` filename parse.

    mutagen is imported lazily so this module imports cleanly without it.
    """
    fmt = path.suffix.lstrip(".").lower() or None
    artist = title = album = None
    bitrate = None
    try:
        import mutagen

        audio = mutagen.File(path, easy=True)
    except Exception:
        audio = None
    if audio is not None:
        artist = _first(audio.get("artist"))
        title = _first(audio.get("title"))
        album = _first(audio.get("album"))
        info = getattr(audio, "info", None)
        rate = getattr(info, "bitrate", None)
        if isinstance(rate, int) and rate > 0:
            bitrate = rate // 1000

    if not artist or not title:
        parsed_artist, parsed_title = _parse_filename(path.stem)
        artist = artist or parsed_artist
        title = title or parsed_title

    return TrackMeta(artist=artist, title=title, album=album, format=fmt, bitrate_kbps=bitrate)


def _first(value: object) -> str | None:
    if isinstance(value, list) and value:
        return str(value[0])
    if isinstance(value, str):
        return value
    return None


def _parse_filename(stem: str) -> tuple[str | None, str | None]:
    # Common download convention: "Artist - Title".
    if " - " in stem:
        artist, _, title = stem.partition(" - ")
        return artist.strip() or None, title.strip() or None
    return None, stem.strip() or None


# --------------------------------------------------------------------------- #
# Normalization + quality
# --------------------------------------------------------------------------- #


def _norm_text(value: str | None) -> str:
    if not value:
        return ""
    return _NON_ALNUM.sub(" ", value.lower()).strip()


def normalize_track_key(artist: str | None, title: str | None) -> str:
    """A dedup key from artist+title: case/punctuation-insensitive, word-preserving.

    Remix/edit suffixes are *kept* (they live in the title's words), so
    "Glue" and "Glue (Bicep Remix)" yield distinct keys and never merge.
    """
    return f"{_norm_text(artist)}|{_norm_text(title)}"


def quality_rank(
    fmt: str | None, *, bitrate_kbps: int | None = None, size: int = 0
) -> tuple[int, int, int]:
    """Sortable quality: (is_lossless, bitrate, size). Larger is better."""
    lossless = 1 if (fmt or "").lower() in LOSSLESS_FORMATS else 0
    return (lossless, bitrate_kbps or 0, size)


# --------------------------------------------------------------------------- #
# Filename rendering
# --------------------------------------------------------------------------- #


class _DefaultDict(dict[str, str]):
    """Format mapping that yields '' for any missing token."""

    def __missing__(self, key: str) -> str:
        return ""


def _sanitize_token(value: str | None) -> str:
    cleaned = _ILLEGAL_TOKEN_CHARS.sub("", value or "")
    return _WS.sub(" ", cleaned).strip()


def render_relative_path(name_format: str, meta: TrackMeta) -> Path:
    """Render ``name_format`` into a relative path (without extension).

    Tokens are sanitized individually so a literal "/" in the template still
    produces subdirectories. Falls back to a placeholder if the result is empty.
    """
    tokens = _DefaultDict(
        artist=_sanitize_token(meta.artist),
        title=_sanitize_token(meta.title),
        album=_sanitize_token(meta.album),
        key="",
        bpm="",
    )
    rendered = name_format.format_map(tokens).strip().strip("/")
    # Collapse separator artefacts from empty tokens (e.g. " - " with no artist).
    rendered = re.sub(r"^\s*-\s*|\s*-\s*$", "", rendered).strip()
    if not rendered:
        rendered = "unknown"
    return Path(rendered)


# --------------------------------------------------------------------------- #
# Transcoding (ffmpeg, injectable)
# --------------------------------------------------------------------------- #

Transcoder = Callable[[Path, Path], None]


def ffmpeg_transcode_to_flac(src: Path, dst: Path) -> None:  # pragma: no cover - needs ffmpeg
    """Transcode ``src`` to FLAC at ``dst`` using ffmpeg."""
    subprocess.run(  # noqa: S603 - fixed argv, paths from our own pipeline
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c:a", "flac", str(dst)],
        check=True,
    )


# --------------------------------------------------------------------------- #
# Ingest
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Ingested:
    path: Path
    content_hash: str
    meta: TrackMeta
    transcoded: bool


def ingest_path(
    src: Path,
    *,
    settings: Settings,
    reader: Callable[[Path], TrackMeta] = read_metadata,
    transcoder: Transcoder = ffmpeg_transcode_to_flac,
) -> Ingested:
    """Bring ``src`` into the canonical library and return its final identity.

    Transcodes ``.wav`` → FLAC when enabled, lays the file out under
    ``library.path`` per ``name_format``, and computes the content hash of the
    final file. Idempotent: a file already at its target location is left in place.
    """
    library_root = settings.library.path
    working = src
    transcoded = False

    if src.suffix.lower() == ".wav" and settings.library.transcode_wav_to_flac:
        flac_path = src.with_suffix(".flac")
        transcoder(src, flac_path)
        src.unlink(missing_ok=True)
        working = flac_path
        transcoded = True

    meta = reader(working)
    rel = render_relative_path(settings.library.name_format, meta)
    target = (library_root / rel).with_suffix(working.suffix.lower())

    if target.resolve() != working.resolve():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(working), str(target))

    return Ingested(
        path=target,
        content_hash=hash_file(target),
        meta=meta,
        transcoded=transcoded,
    )


@dataclass
class IngestSummary:
    ingested: int = 0
    deduped: int = 0  # collapsed because the content was already present
    failed: int = 0
    failures: list[tuple[int, str]] = field(default_factory=list)


def ingest_tracks(
    db: Database,
    settings: Settings,
    *,
    reader: Callable[[Path], TrackMeta] = read_metadata,
    transcoder: Transcoder = ffmpeg_transcode_to_flac,
) -> IngestSummary:
    """Organize freshly-downloaded tracks into the canonical library.

    For each ``downloaded`` track: transcode WAV→FLAC (if enabled), lay it out
    per ``name_format``, and update its DB row with the new path/hash/format.
    Idempotent — a file already at its canonical location is left in place.
    """
    summary = IngestSummary()
    for track in db.tracks_by_status(TrackStatus.DOWNLOADED):
        src = Path(track.filepath)
        if not src.exists():
            summary.failed += 1
            summary.failures.append((track.id, "file missing"))
            continue
        # Prefer the metadata sync already captured (from the index) over a
        # filename guess, falling back to file tags for anything missing.
        hinted = _hinted_reader(reader, track)
        try:
            ingested = ingest_path(src, settings=settings, reader=hinted, transcoder=transcoder)
        except (OSError, RuntimeError) as exc:  # ffmpeg/move failures must not abort the batch
            summary.failed += 1
            summary.failures.append((track.id, str(exc)))
            continue
        kept = db.update_track_file(
            track.id,
            filepath=str(ingested.path),
            content_hash=ingested.content_hash,
            format=ingested.path.suffix.lstrip(".").lower() or None,
        )
        if kept:
            summary.ingested += 1
        else:
            summary.deduped += 1
    return summary


def _hinted_reader(
    reader: Callable[[Path], TrackMeta], track: Track
) -> Callable[[Path], TrackMeta]:
    def _read(path: Path) -> TrackMeta:
        meta = reader(path)
        # The sync-recorded values (from the playlist/index) are authoritative;
        # fall back to file tags / filename only for fields sync didn't capture.
        return TrackMeta(
            artist=track.artist or meta.artist,
            title=track.title or meta.title,
            album=track.album or meta.album,
            format=meta.format,
            bitrate_kbps=meta.bitrate_kbps,
        )

    return _read


# --------------------------------------------------------------------------- #
# Dedup
# --------------------------------------------------------------------------- #


@dataclass
class DedupResult:
    kept: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    files_deleted: list[str] = field(default_factory=list)


def _track_quality(track: Track) -> tuple[int, int, int]:
    path = Path(track.filepath)
    size = path.stat().st_size if path.exists() else 0
    bitrate: int | None = None
    if path.exists():
        bitrate = read_metadata(path).bitrate_kbps
    return quality_rank(track.format, bitrate_kbps=bitrate, size=size)


def dedup(db: Database, *, dry_run: bool = False) -> DedupResult:
    """Collapse tracks sharing a normalized artist+title key.

    Keeps the highest-quality copy (lossless > bitrate > size) and removes the
    rest — both the DB row (cascading its analysis) and, when the file lives in
    the library, the file itself. Content-hash duplicates are already impossible
    (the ``tracks.content_hash`` UNIQUE constraint), so this handles the
    same-song-different-encoding case.
    """
    result = DedupResult()
    groups: dict[str, list[Track]] = {}
    for status in ("downloaded", "analyzed", "tagged"):
        for track in db.tracks_by_status(status):
            key = normalize_track_key(track.artist, track.title)
            groups.setdefault(key, []).append(track)

    for tracks in groups.values():
        if len(tracks) < 2:
            if tracks:
                result.kept.append(tracks[0].id)
            continue
        keeper = max(tracks, key=_track_quality)
        result.kept.append(keeper.id)
        for track in tracks:
            if track.id == keeper.id:
                continue
            result.removed.append(track.id)
            if not dry_run:
                _delete_track(db, track, result)

    return result


def _delete_track(db: Database, track: Track, result: DedupResult) -> None:
    path = Path(track.filepath)
    if path.exists():
        path.unlink()
        result.files_deleted.append(str(path))
    db.conn.execute("DELETE FROM tracks WHERE id = ?", (track.id,))
    db.conn.commit()
