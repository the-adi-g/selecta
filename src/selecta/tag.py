# SPDX-License-Identifier: AGPL-3.0-or-later
"""Format-aware tag writing into the fields rekordbox reads."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from selecta.config import Settings
from selecta.db import Analysis, Database, TrackStatus
from selecta.hashing import hash_file

_log = logging.getLogger(__name__)


__all__ = [
    "NO_PLAYLIST_COMMENT",
    "DEFAULT_GENRE_VOCAB",
    "TagError",
    "TagSummary",
    "TagValues",
    "map_vocab",
    "tag_tracks",
    "write_tags",
]


class TagError(RuntimeError):
    """Raised when a file's format has no usable tag container."""


# --- Controlled vocabulary (DJ-friendly; merged with user overrides from config) ---

DEFAULT_GENRE_VOCAB: dict[str, str] = {
    "deep house": "House",
    "tech house": "House",
    "house": "House",
    "techno": "Techno",
    "minimal": "Techno",
    "drum and bass": "DnB",
    "drum & bass": "DnB",
    "dnb": "DnB",
    "jungle": "DnB",
    "ambient": "Ambient",
    "downtempo": "Downtempo",
    "disco": "Disco",
    "funk": "Funk",
    "trance": "Trance",
    "electro": "Electro",
    "breakbeat": "Breaks",
}


def map_vocab(label: str | None, vocab: dict[str, str]) -> str | None:
    """Map a raw label through the controlled vocabulary.

    Unknown labels pass through unchanged (better a raw label than a dropped
    one). ``None``/empty maps to ``None``.
    """
    if not label:
        return None
    return vocab.get(label.strip().lower(), label)


# --- The value bundle written to a file ---------------------------------


# What the Comment says for a track in no playlist: manual imports, and
# anything whose playlist was unwatched or deleted upstream. A literal marker
# beats an empty field because "Comments contains" is the only handle
# rekordbox Intelligent Playlists give us.
NO_PLAYLIST_COMMENT = "No playlist"


@dataclass(frozen=True)
class TagValues:
    bpm: float | None = None
    key: str | None = None  # musical key (e.g. "Am")
    camelot: str | None = None  # harmonic code (e.g. "8A") -> goes in the key field
    genre: str | None = None
    playlists: tuple[str, ...] = ()  # source playlist names

    @property
    def key_field(self) -> str | None:
        """What lands in the file's key field: Camelot first (for harmonic sort)."""
        return self.camelot or self.key

    @property
    def comment(self) -> str:
        """Lean by design: only what no other field carries.

        Key/Camelot live in the key field — the comment carries just where the
        track came from, because rekordbox Intelligent Playlists can filter
        Comments but not Grouping.

        A track belonging to no playlist says so rather than leaving the field
        empty: an empty Comment cannot be matched by any Intelligent Playlist
        condition, which made a third of a real library unsortable.
        """
        if self.playlists:
            return "From " + ", ".join(self.playlists)
        return NO_PLAYLIST_COMMENT


# --- Format-aware writers -----------------------------------------------


def _clear_retired(remove: Callable[..., object], keys: tuple[str, ...]) -> None:
    """Delete tags selecta used to write and no longer does.

    Dropping the write alone would leave every previously-tagged file carrying
    a stale value forever — a whole library still reading "Deep" in Grouping
    and 3-4 stars in Rating, with nothing to correct it. Removing the field is
    part of writing the file, so a ``tag --refresh`` cleans them out.

    ``remove`` is the container's own deleter (``ID3.delall`` or ``dict.pop``);
    both tolerate a key that is not present, ``pop`` given a default.
    """
    for key in keys:
        try:
            remove(key, None) if remove.__name__ == "pop" else remove(key)
        except KeyError:  # pragma: no cover - both deleters are absent-tolerant
            pass


def write_tags(path: Path, values: TagValues) -> None:
    """Write ``values`` into ``path`` using the writer for its format."""
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        writer = _write_mp3
    elif suffix in (".flac", ".ogg", ".oga"):
        writer = _write_vorbis
    elif suffix in (".m4a", ".mp4", ".m4b"):
        writer = _write_mp4
    elif suffix == ".wav":
        raise TagError(f"{path} is WAV (no tag container); transcode to FLAC on ingest.")
    else:
        raise TagError(f"Unsupported format for tagging: {path.suffix!r}")
    writer(path, values)


def _write_mp3(path: Path, values: TagValues) -> None:
    from mutagen.id3 import COMM, ID3, TBPM, TCON, TKEY, ID3NoHeaderError

    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()

    if values.bpm is not None:
        tags.setall("TBPM", [TBPM(encoding=3, text=str(round(values.bpm)))])
    if values.key_field:
        tags.setall("TKEY", [TKEY(encoding=3, text=values.key_field)])
    if values.genre:
        tags.setall("TCON", [TCON(encoding=3, text=values.genre)])
    if values.comment:
        tags.setall("COMM", [COMM(encoding=3, lang="eng", desc="", text=values.comment)])
    _clear_retired(tags.delall, ("GRP1", "POPM"))
    tags.save(path)


def _write_vorbis(path: Path, values: TagValues) -> None:
    import mutagen

    audio = mutagen.File(path)
    if audio is None:
        raise TagError(f"Could not open {path} as a Vorbis-tagged file")
    if values.bpm is not None:
        audio["BPM"] = str(round(values.bpm))
    if values.key_field:
        audio["INITIALKEY"] = values.key_field
    if values.genre:
        audio["GENRE"] = values.genre
    if values.comment:
        audio["COMMENT"] = values.comment
    _clear_retired(audio.pop, ("GROUPING", "RATING"))
    audio.save()


def _write_mp4(path: Path, values: TagValues) -> None:
    from mutagen.mp4 import MP4, MP4FreeForm

    audio = MP4(path)
    if values.bpm is not None:
        audio["tmpo"] = [int(round(values.bpm))]
    if values.key_field:
        atom = "----:com.apple.iTunes:initialkey"
        audio[atom] = [MP4FreeForm(values.key_field.encode("utf-8"))]
    if values.genre:
        audio["\xa9gen"] = [values.genre]
    if values.comment:
        audio["\xa9cmt"] = [values.comment]
    _clear_retired(audio.pop, ("\xa9grp", "rate"))
    audio.save()


# --- Orchestration ------------------------------------------------------


@dataclass
class TagSummary:
    tagged: int = 0
    failed: int = 0
    failures: list[tuple[int, str]] = field(default_factory=list)


def _build_values(
    analysis: Analysis,
    *,
    genre_vocab: dict[str, str],
    source_names: list[str],
) -> TagValues:
    return TagValues(
        bpm=analysis.bpm,
        key=analysis.key,
        camelot=analysis.camelot,
        genre=map_vocab(analysis.genre, genre_vocab),
        playlists=tuple(n for n in source_names if n),
    )


def tag_tracks(db: Database, settings: Settings, *, refresh: bool = False) -> TagSummary:
    """Tag every ``analyzed`` track and advance it to ``tagged``.

    Idempotent and resumable: only ``analyzed`` tracks are selected, and the
    writers replace just the mapped fields. With ``refresh=True``, already
    ``tagged`` tracks are re-written too — useful after changing the vocab or
    the tag layout without re-analyzing any audio.
    """
    genre_vocab = {**DEFAULT_GENRE_VOCAB, **settings.tagging.genre_vocab}
    summary = TagSummary()

    tracks = db.tracks_by_status(TrackStatus.ANALYZED)
    if refresh:
        tracks = tracks + db.tracks_by_status(TrackStatus.TAGGED)
    if tracks:
        _log.info("tagging %d track(s)%s", len(tracks), " (refresh)" if refresh else "")
    for track in tracks:
        analysis = db.get_analysis(track.id)
        if analysis is None:
            summary.failed += 1
            summary.failures.append((track.id, "no analysis row"))
            continue
        try:
            values = _build_values(
                analysis,
                genre_vocab=genre_vocab,
                source_names=db.playlist_names_for_track(track.id),
            )
            path = Path(track.filepath)
            write_tags(path, values)
            # Writing tags changes the file's bytes: refresh the stored
            # content hash or every tagged file looks "new" to hash-based
            # dedup and import forever after.
            db.update_track_file(
                track.id,
                filepath=track.filepath,
                content_hash=hash_file(path),
                format=track.format,
            )
        except (TagError, OSError) as exc:
            _log.error("tagging failed for track %d (%s): %s", track.id, track.filepath, exc)
            summary.failed += 1
            summary.failures.append((track.id, str(exc)))
            continue
        db.set_status(track.id, TrackStatus.TAGGED)
        summary.tagged += 1
    return summary

