# SPDX-License-Identifier: AGPL-3.0-or-later
"""Library ingest: metadata, naming, WAV→FLAC transcode, and dedup."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from selecta.config import Settings
from selecta.db import Database, EventKind, Track, TrackStatus
from selecta.hashing import hash_file

_log = logging.getLogger(__name__)

__all__ = [
    "AUDIO_SUFFIXES",
    "DedupResult",
    "Ingested",
    "IngestSummary",
    "LOSSLESS_FORMATS",
    "TRANSCODE_TO_FLAC_SUFFIXES",
    "ReconcileResult",
    "TrackMeta",
    "Transcoder",
    "dedup",
    "ingest_path",
    "ingest_tracks",
    "normalize_track_key",
    "quality_rank",
    "read_metadata",
    "reconcile",
    "relayout_tracks",
    "render_relative_path",
]

# What the pipeline recognizes as audio. Both spellings of the same knowledge
# live here — extension-with-dot for path checks, bare for the `format` column —
# so sync and importer stop keeping a second, drifting copy.
AUDIO_SUFFIXES = frozenset(
    {".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".oga", ".opus", ".wav", ".aiff", ".aif"}
)

# Formats that carry full audio resolution; ranked above any lossy encode.
LOSSLESS_FORMATS = frozenset({"flac", "wav", "aiff", "aif", "alac"})

# Lossless containers we re-encode to FLAC on ingest. WAV has no tag container
# at all; AIFF nominally carries ID3 in a chunk, but the ones DJ tools emit are
# routinely malformed (a zero-length "ID3 " chunk is enough to make every
# reader refuse the file) and there is no way to tag what cannot be parsed.
# FLAC is lossless, materially smaller, and universally readable — including by
# rekordbox — so the conversion costs nothing but the original container.
TRANSCODE_TO_FLAC_SUFFIXES = frozenset({".wav", ".aiff", ".aif"})

# Characters illegal/awkward in a path segment (we sanitize tokens, not the
# template, so an intentional "/" in name_format can still create subdirs).
# Separators are split out because they carry meaning — see _sanitize_token.
_PATH_SEPARATORS = re.compile(r"\s*[\\/]\s*")
_ILLEGAL_TOKEN_CHARS = re.compile(r'[:*?"<>|\x00-\x1f]')
_WS = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


# --- Metadata -----------------------------------------------------------


@dataclass(frozen=True)
class TrackMeta:
    artist: str | None = None
    title: str | None = None
    album: str | None = None
    format: str | None = None
    bitrate_kbps: int | None = None
    isrc: str | None = None


def read_metadata(path: Path) -> TrackMeta:
    """Read tags via mutagen, falling back to an ``Artist - Title`` filename parse.

    mutagen is imported lazily so this module imports cleanly without it.
    """
    fmt = path.suffix.lstrip(".").lower() or None
    artist = title = album = isrc = None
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
        isrc = _normalize_isrc(_first(audio.get("isrc")))
        info = getattr(audio, "info", None)
        rate = getattr(info, "bitrate", None)
        if isinstance(rate, int) and rate > 0:
            bitrate = rate // 1000
    if audio is not None and isrc is None and fmt in ("m4a", "mp4"):
        isrc = _read_mp4_isrc(path)

    if not artist or not title:
        parsed_artist, parsed_title = _parse_filename(path.stem)
        artist = artist or parsed_artist
        title = title or parsed_title

    return TrackMeta(
        artist=artist, title=title, album=album, format=fmt, bitrate_kbps=bitrate, isrc=isrc
    )


def _normalize_isrc(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().upper().replace("-", "")
    return cleaned or None


def _read_mp4_isrc(path: Path) -> str | None:
    """MP4 files carry ISRC in a freeform iTunes atom, invisible to easy tags."""
    try:
        import mutagen

        raw = mutagen.File(path)
        values = raw.get("----:com.apple.iTunes:ISRC") if raw is not None else None
    except Exception:
        return None
    if not values:
        return None
    first = values[0]
    text = first.decode("utf-8", "ignore") if isinstance(first, bytes) else str(first)
    return _normalize_isrc(text)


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


# --- Normalization + quality --------------------------------------------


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


# --- Filename rendering -------------------------------------------------


class _DefaultDict(dict[str, str]):
    """Format mapping that yields '' for any missing token."""

    def __missing__(self, key: str) -> str:
        return ""


def _sanitize_token(value: str | None) -> str:
    # Path separators are ID3v2.3's multi-value delimiter ("Arno Cost/Norman
    # Doray"), so they become a list separator rather than vanishing — deleting
    # them welded collaborators into one name ("Arno CostNorman Doray"). A band
    # whose name genuinely contains a slash reads as "AC, DC"; that is rarer
    # than a collab, and no filesystem can hold the slash either way.
    listed = _PATH_SEPARATORS.sub(", ", value or "")
    cleaned = _ILLEGAL_TOKEN_CHARS.sub("", listed)
    return _WS.sub(" ", cleaned).strip().strip(",").strip()


def render_relative_path(name_format: str, meta: TrackMeta) -> Path:
    """Render ``name_format`` into a relative path (without extension).

    Tokens are sanitized individually so a literal "/" in the template still
    produces subdirectories. Falls back to a placeholder if the result is empty.
    """
    tokens = _DefaultDict(
        artist=_sanitize_token(meta.artist),
        title=_sanitize_token(meta.title),
        album=_sanitize_token(meta.album),
    )
    rendered = name_format.format_map(tokens).strip().strip("/")
    # Collapse separator artefacts from empty tokens (e.g. " - " with no artist).
    rendered = re.sub(r"^\s*-\s*|\s*-\s*$", "", rendered).strip()
    if not rendered:
        rendered = "unknown"
    return Path(rendered)


# --- Transcoding (ffmpeg, injectable) -----------------------------------

Transcoder = Callable[[Path, Path], None]


def ffmpeg_transcode_to_flac(src: Path, dst: Path) -> None:  # pragma: no cover - needs ffmpeg
    """Transcode ``src`` to FLAC at ``dst`` using ffmpeg."""
    subprocess.run(  # noqa: S603 - fixed argv, paths from our own pipeline
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c:a", "flac", str(dst)],
        check=True,
    )


# --- Ingest -------------------------------------------------------------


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
    known_hash: str | None = None,
) -> Ingested:
    """Bring ``src`` into the canonical library and return its final identity.

    Transcodes ``.wav`` → FLAC when enabled, lays the file out under
    ``library.path`` per ``name_format``, and computes the content hash of the
    final file. Idempotent: a file already at its target location is left in place.

    ``known_hash`` is ``src``'s digest if the caller already has one. It is
    reused rather than recomputed, because hashing reads the whole file and a
    lossless track is tens of megabytes — sync and import each hashed once to
    register the track, and ingest hashed the very same bytes again a moment
    later. Passing it asserts it matches ``src`` *now*; it is dropped as soon as
    transcoding rewrites the bytes, and a move preserves them.
    """
    library_root = settings.library.path
    working = src
    transcoded = False
    working_hash = known_hash

    if src.suffix.lower() in TRANSCODE_TO_FLAC_SUFFIXES and settings.library.transcode_to_flac:
        flac_path = src.with_suffix(".flac")
        transcoder(src, flac_path)
        src.unlink(missing_ok=True)
        working = flac_path
        transcoded = True
        working_hash = None  # different bytes now

    meta = reader(working)
    rel = render_relative_path(settings.library.name_format, meta)
    # Append the extension as a string, not via with_suffix: a rendered name can
    # legitimately contain dots ("Glue 2.0", "Mr. Saxobeat") and with_suffix would
    # truncate everything after the last one.
    base = library_root / rel
    target = base.with_name(base.name + working.suffix.lower())

    if target.resolve() != working.resolve():
        if target.exists() and _same_content(target, working, working_hash):
            # Identical content already in the library — drop the duplicate source
            # and keep the canonical copy in place (idempotent re-ingest).
            working.unlink(missing_ok=True)
            # The canonical file's bytes are the ones we just matched.
            return Ingested(
                path=target,
                content_hash=working_hash or hash_file(target),
                meta=meta,
                transcoded=transcoded,
            )
        # A *different* file already occupies this name (distinct rips that
        # render to the same path) — disambiguate rather than overwrite it.
        target = _free_path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(working), str(target))

    return Ingested(
        path=target,
        # A move preserves content, so the source's digest still describes it.
        content_hash=working_hash or hash_file(target),
        meta=meta,
        transcoded=transcoded,
    )


def _same_content(target: Path, working: Path, working_hash: str | None) -> bool:
    """Whether two files hold identical bytes, hashing as little as possible.

    Different sizes rule out a match without reading either file, which is the
    common case when two distinct rips render to the same name.
    """
    if target.stat().st_size != working.stat().st_size:
        return False
    return hash_file(target) == (working_hash or hash_file(working))


def _free_path(target: Path) -> Path:
    """Return ``target`` if free, else the same name with a ``(2)``/``(3)`` suffix."""
    if not target.exists():
        return target
    stem, suffix, parent = target.stem, target.suffix, target.parent
    n = 2
    while (cand := parent / f"{stem} ({n}){suffix}").exists():
        n += 1
    return cand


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
        # The row's hash was computed from this very file when it was registered
        # (by sync's index pass or by import), and nothing in the pipeline
        # rewrites a downloaded file before ingest moves it.
        try:
            ingested = ingest_path(
                src,
                settings=settings,
                reader=hinted,
                transcoder=transcoder,
                known_hash=track.content_hash,
            )
        except (OSError, RuntimeError) as exc:  # ffmpeg/move failures must not abort the batch
            _log.error("ingest failed for track %d (%s): %s", track.id, src, exc)
            summary.failed += 1
            summary.failures.append((track.id, str(exc)))
            continue
        _log.debug(
            "ingested %s -> %s%s", src, ingested.path,
            " (transcoded)" if ingested.transcoded else "",
        )
        kept = db.update_track_file(
            track.id,
            filepath=str(ingested.path),
            content_hash=ingested.content_hash,
            format=ingested.path.suffix.lstrip(".").lower() or None,
        )
        if kept:
            if not (track.title and track.artist and track.isrc):
                # Album rows in the index carry no per-file title; fill the DB
                # row from the file's own tags so dedup and tagging can key on it.
                #
                # ISRC is checked separately because sockseek's index has no
                # ISRC column at all: a sync row arrives with artist+title but
                # never an ISRC, and ISRC is the *only* identifier that survives
                # artist-spelling drift ("SOSA" vs "Sosa UK"). Without this the
                # row falls back to normalized artist+title, misses the copy
                # already in the library, and dedup keeps both. fill_track_meta
                # COALESCEs, so nothing already known is overwritten.
                meta = reader(ingested.path)
                db.fill_track_meta(
                    track.id, title=meta.title, artist=meta.artist, album=meta.album,
                    isrc=meta.isrc,
                )
            summary.ingested += 1
        else:
            summary.deduped += 1
    return summary


@dataclass
class RelayoutSummary:
    renamed: int = 0
    failed: int = 0
    failures: list[tuple[int, str]] = field(default_factory=list)


def relayout_tracks(db: Database, settings: Settings) -> RelayoutSummary:
    """Rename already-ingested files that no longer match ``name_format``.

    Ingest lays a file out exactly once, when it arrives. Two things later
    invalidate that name and nothing else repairs them:

    * ``_free_path`` disambiguation. Two rips of one recording collide, the
      loser lands as "Track (2)", then dedup deletes the *winner* because the
      loser was the better copy — leaving the only surviving file wearing a
      "(2)" that now says "duplicate" to every DJ tool reading the folder.
    * A changed ``name_format`` or token-sanitising rule, which otherwise only
      applies to music that happens to arrive afterwards.

    Only files under ``library.path`` are touched, and only when the rendered
    name actually differs — so this is a no-op on a settled library and safe to
    run every scan. Content is unchanged, so the hash carries over untouched.
    """
    summary = RelayoutSummary()
    root = settings.library.path.resolve()
    for status in (TrackStatus.DOWNLOADED, TrackStatus.ANALYZED, TrackStatus.TAGGED):
        for track in db.tracks_by_status(status):
            current = Path(track.filepath)
            if not current.exists() or not current.resolve().is_relative_to(root):
                continue
            meta = TrackMeta(artist=track.artist, title=track.title, album=track.album)
            base = root / render_relative_path(settings.library.name_format, meta)
            target = base.with_name(base.name + current.suffix.lower())
            if target == current.resolve():
                continue
            target = _free_path(target)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(current), str(target))
            except OSError as exc:
                _log.error("relayout failed for track %d (%s): %s", track.id, current, exc)
                summary.failed += 1
                summary.failures.append((track.id, str(exc)))
                continue
            db.update_track_file(
                track.id,
                filepath=str(target),
                content_hash=track.content_hash,  # a move preserves the bytes
                format=target.suffix.lstrip(".").lower() or None,
            )
            _log.info("relayout: %s -> %s", current.name, target.name)
            summary.renamed += 1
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
            isrc=track.isrc or meta.isrc,
        )

    return _read


# --- Dedup --------------------------------------------------------------


@dataclass
class DedupResult:
    kept: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    files_deleted: list[str] = field(default_factory=list)


def _track_quality(track: Track) -> tuple[int, int, int]:
    path = Path(track.filepath)
    if not path.exists():
        # A row whose file is missing must never out-rank a present file (else
        # dedup would keep the phantom and delete the only playable copy).
        return (-1, -1, -1)
    bitrate = read_metadata(path).bitrate_kbps
    return quality_rank(track.format, bitrate_kbps=bitrate, size=path.stat().st_size)


@dataclass
class ReconcileResult:
    forgotten: list[int] = field(default_factory=list)


def reconcile(db: Database) -> ReconcileResult:
    """Sync the DB to disk: forget tracks whose files no longer exist.

    Deleting a file from the library is treated as intent — the row (and its
    analysis/memberships, via cascade) is removed so the ledger matches disk.
    Nothing is re-downloaded (sockseek's own index remembers it was fetched;
    use ``enqueue`` to get a track back) and Spotify is never touched.
    """
    result = ReconcileResult()
    for track in db.all_tracks():
        if not Path(track.filepath).exists():
            _log.info(
                "forgetting track %d (%s - %s): file gone from %s",
                track.id, track.artist, track.title, track.filepath,
            )
            db.record_event(
                EventKind.TRACK_FORGOTTEN,
                track_id=track.id,
                title=track.title,
                artist=track.artist,
                detail=track.filepath,
            )
            db.delete_track(track.id)
            result.forgotten.append(track.id)
    return result


def dedup(db: Database) -> DedupResult:
    """Collapse duplicate recordings: same ISRC, or same normalized artist+title.

    Keeps the highest-quality copy (lossless > bitrate > size) and removes the
    rest — both the DB row (cascading its analysis) and, when the file lives in
    the library, the file itself. Content-hash duplicates are already impossible
    (the ``tracks.content_hash`` UNIQUE constraint), so this handles the
    same-song-different-encoding case.
    """
    result = DedupResult()
    groups: dict[str, list[Track]] = {}
    isrc_group: dict[str, str] = {}  # ISRC -> group key: same recording, any spelling
    for status in ("downloaded", "analyzed", "tagged"):
        for track in db.tracks_by_status(status):
            key = normalize_track_key(track.artist, track.title)
            if track.isrc:
                key = isrc_group.setdefault(track.isrc, key)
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
            _delete_track(db, track, result, keeper=keeper)

    return result


def _delete_track(
    db: Database, track: Track, result: DedupResult, *, keeper: Track | None = None
) -> None:
    path = Path(track.filepath)
    # Never unlink the file the keeper points at (defends against two rows that
    # somehow share a path — see ingest collision handling).
    keeper_path = Path(keeper.filepath).resolve() if keeper is not None else None
    if path.exists() and (keeper_path is None or path.resolve() != keeper_path):
        _log.info("dedup: deleting %s (%s - %s), keeping %s", path, track.artist,
                  track.title, keeper.filepath if keeper else "nothing")
        path.unlink()
        result.files_deleted.append(str(path))
    if keeper is not None:
        # The keeper inherits the loser's playlist memberships and any ISRC the
        # loser knew.
        db.reassign_memberships(from_track=track.id, to_track=keeper.id)
        db.fill_track_meta(keeper.id, isrc=track.isrc)
        db.record_event(
            EventKind.TRACK_REPLACED,
            track_id=keeper.id,
            title=track.title,
            artist=track.artist,
            detail=f"kept #{keeper.id} ({keeper.format or '?'}), "
            f"removed {track.format or '?'} {track.filepath}",
        )
    db.delete_track(track.id)
