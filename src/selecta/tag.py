# SPDX-License-Identifier: AGPL-3.0-or-later
"""Format-aware tag writing with mutagen, mapped to rekordbox fields (PRD §7).

The tag mapping is the whole contract with rekordbox. Each feature is written
into the field rekordbox reads and exposes as a sortable column, in the right
container per format:

==========  ==============  ===================  =========================
feature     mp3 (ID3v2.4)   flac/ogg (Vorbis)    m4a (MP4 atom)
==========  ==============  ===================  =========================
BPM         TBPM            BPM                  tmpo
Key         TKEY            INITIALKEY           ----:com.apple.iTunes:initialkey
Comment     COMM            COMMENT              ©cmt   (camelot + energy)
Genre       TCON            GENRE                ©gen
Grouping    GRP1            GROUPING             ©grp   (mood + source playlist)
==========  ==============  ===================  =========================

Writing is **idempotent** (re-tagging replaces only these fields, leaving any
other tags intact) and the **Camelot code goes in the key field** so rekordbox's
Key column sorts harmonically (the musical key + energy live in the comment).

mutagen is pure-Python; ``.wav`` has no tag container (handled upstream by the
library's WAV→FLAC transcode), so it is rejected here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from selecta.config import Settings
from selecta.db import Analysis, Database, Track, TrackStatus

__all__ = [
    "DEFAULT_GENRE_VOCAB",
    "DEFAULT_MOOD_VOCAB",
    "TagValues",
    "TagError",
    "map_vocab",
    "tag_tracks",
    "write_tags",
]


class TagError(RuntimeError):
    """Raised when a file's format has no usable tag container."""


# --------------------------------------------------------------------------- #
# Controlled vocabulary (DJ-friendly; merged with user overrides from config)
# --------------------------------------------------------------------------- #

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

DEFAULT_MOOD_VOCAB: dict[str, str] = {
    "happy": "Uplifting",
    "party": "Peak",
    "aggressive": "Peak",
    "energetic": "Peak",
    "relaxed": "Chill",
    "calm": "Chill",
    "sad": "Deep",
    "acoustic": "Organic",
}


def map_vocab(label: str | None, vocab: dict[str, str]) -> str | None:
    """Map a raw label through the controlled vocabulary.

    Unknown labels pass through unchanged (better a raw label than a dropped
    one). ``None``/empty maps to ``None``.
    """
    if not label:
        return None
    return vocab.get(label.strip().lower(), label)


# --------------------------------------------------------------------------- #
# The value bundle written to a file
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TagValues:
    bpm: float | None = None
    key: str | None = None  # musical key (e.g. "Am")
    camelot: str | None = None  # harmonic code (e.g. "8A") -> goes in the key field
    energy: int | None = None
    genre: str | None = None
    mood: str | None = None
    grouping: str | None = None  # mood + source playlist

    @property
    def key_field(self) -> str | None:
        """What lands in the file's key field: Camelot first (for harmonic sort)."""
        return self.camelot or self.key

    @property
    def comment(self) -> str | None:
        parts: list[str] = []
        if self.key:
            parts.append(f"Key {self.key}")
        if self.camelot:
            parts.append(f"Camelot {self.camelot}")
        if self.energy is not None:
            parts.append(f"Energy {self.energy}")
        return " | ".join(parts) or None


# --------------------------------------------------------------------------- #
# Format-aware writers
# --------------------------------------------------------------------------- #


def write_tags(path: Path, values: TagValues, *, dry_run: bool = False) -> None:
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
    if dry_run:
        return
    writer(path, values)


def _write_mp3(path: Path, values: TagValues) -> None:
    from mutagen.id3 import COMM, GRP1, ID3, TBPM, TCON, TKEY, ID3NoHeaderError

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
    if values.grouping:
        tags.setall("GRP1", [GRP1(encoding=3, text=values.grouping)])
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
    if values.grouping:
        audio["GROUPING"] = values.grouping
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
    if values.grouping:
        audio["\xa9grp"] = [values.grouping]
    audio.save()


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


@dataclass
class TagSummary:
    tagged: int = 0
    failed: int = 0
    failures: list[tuple[int, str]] = field(default_factory=list)


def _build_values(
    analysis: Analysis,
    *,
    genre_vocab: dict[str, str],
    mood_vocab: dict[str, str],
    source_names: list[str],
) -> TagValues:
    mood = map_vocab(analysis.mood, mood_vocab)
    grouping_parts = [p for p in [mood, *source_names] if p]
    return TagValues(
        bpm=analysis.bpm,
        key=analysis.key,
        camelot=analysis.camelot,
        energy=analysis.energy,
        genre=map_vocab(analysis.genre, genre_vocab),
        mood=mood,
        grouping=" | ".join(dict.fromkeys(grouping_parts)) or None,
    )


def tag_tracks(db: Database, settings: Settings, *, dry_run: bool = False) -> TagSummary:
    """Tag every ``analyzed`` track and advance it to ``tagged``.

    Idempotent and resumable: only ``analyzed`` tracks are selected, and the
    writers replace just the mapped fields.
    """
    genre_vocab = {**DEFAULT_GENRE_VOCAB, **settings.tagging.genre_vocab}
    mood_vocab = {**DEFAULT_MOOD_VOCAB, **settings.tagging.mood_vocab}
    summary = TagSummary()

    for track in db.tracks_by_status(TrackStatus.ANALYZED):
        analysis = db.get_analysis(track.id)
        if analysis is None:
            summary.failed += 1
            summary.failures.append((track.id, "no analysis row"))
            continue
        try:
            values = _build_values(
                analysis,
                genre_vocab=genre_vocab,
                mood_vocab=mood_vocab,
                source_names=_source_names(db, track),
            )
            write_tags(Path(track.filepath), values, dry_run=dry_run)
        except (TagError, OSError) as exc:
            summary.failed += 1
            summary.failures.append((track.id, str(exc)))
            continue
        if not dry_run:
            db.set_status(track.id, TrackStatus.TAGGED)
        summary.tagged += 1
    return summary


def _source_names(db: Database, track: Track) -> list[str]:
    rows = db.conn.execute(
        """
        SELECT p.name FROM playlists p
        JOIN playlist_tracks pt ON pt.playlist_id = p.id
        WHERE pt.track_id = ? AND p.name IS NOT NULL
        ORDER BY p.name
        """,
        (track.id,),
    ).fetchall()
    return [r[0] for r in rows]
