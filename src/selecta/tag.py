# SPDX-License-Identifier: AGPL-3.0-or-later
"""Format-aware tag writing into the fields rekordbox reads."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from selecta import APP_NAME
from selecta.config import Settings
from selecta.db import Analysis, Database, TrackStatus
from selecta.hashing import hash_file

_log = logging.getLogger(__name__)


__all__ = [
    "NO_PLAYLIST_COMMENT",
    "DEFAULT_GENRE_VOCAB",
    "DEFAULT_MOOD_VOCAB",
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
    energy: int | None = None
    genre: str | None = None
    mood: str | None = None
    playlists: tuple[str, ...] = ()  # source playlist names
    grouping: str | None = None  # mood + source playlist

    @property
    def key_field(self) -> str | None:
        """What lands in the file's key field: Camelot first (for harmonic sort)."""
        return self.camelot or self.key

    @property
    def rating_stars(self) -> int | None:
        """Energy is the 1-5 star rating (legacy 1-10 values collapse)."""
        if self.energy is None:
            return None
        return max(1, min(5, (self.energy + 1) // 2 if self.energy > 5 else self.energy))

    @property
    def comment(self) -> str:
        """Lean by design: only what no other field carries.

        Key/Camelot live in the key field, energy in the star rating, mood in
        Grouping — the comment carries just where the track came from, because
        rekordbox Intelligent Playlists can filter Comments but not Grouping.

        A track belonging to no playlist says so rather than leaving the field
        empty: an empty Comment cannot be matched by any Intelligent Playlist
        condition, which made a third of a real library unsortable.
        """
        if self.playlists:
            return "From " + ", ".join(self.playlists)
        return NO_PLAYLIST_COMMENT


# --- Format-aware writers -----------------------------------------------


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


# POPM uses 0-255; the de-facto star scale most players (and rekordbox's tag
# reader) understand.
_POPM_BY_STARS = {1: 51, 2: 102, 3: 153, 4: 204, 5: 255}

# POPM frames are keyed by an "email" naming who set the rating. Ours is the app
# name, so a rename carries the ratings with it instead of orphaning them.
_POPM_OWNER = APP_NAME


def _write_mp3(path: Path, values: TagValues) -> None:
    from mutagen.id3 import COMM, GRP1, ID3, POPM, TBPM, TCON, TKEY, ID3NoHeaderError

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
    if values.rating_stars is not None:
        tags.setall(
            "POPM", [POPM(email=_POPM_OWNER, rating=_POPM_BY_STARS[values.rating_stars])]
        )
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
    if values.rating_stars is not None:
        # 0-100 convention (stars * 20) — the widely-read Vorbis rating form.
        audio["RATING"] = str(values.rating_stars * 20)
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
    if values.rating_stars is not None:
        audio["rate"] = [values.rating_stars * 20]  # 0-100 scale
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
    mood_vocab: dict[str, str],
    source_names: list[str],
) -> TagValues:
    mood = map_vocab(analysis.mood, mood_vocab)
    return TagValues(
        bpm=analysis.bpm,
        key=analysis.key,
        camelot=analysis.camelot,
        energy=analysis.energy,
        genre=map_vocab(analysis.genre, genre_vocab),
        mood=mood,
        playlists=tuple(n for n in source_names if n),
        grouping=mood,  # playlists live in the comment (filterable there)
    )


def tag_tracks(db: Database, settings: Settings, *, refresh: bool = False) -> TagSummary:
    """Tag every ``analyzed`` track and advance it to ``tagged``.

    Idempotent and resumable: only ``analyzed`` tracks are selected, and the
    writers replace just the mapped fields. With ``refresh=True``, already
    ``tagged`` tracks are re-written too — useful after changing the vocab or
    the tag layout without re-analyzing any audio.
    """
    genre_vocab = {**DEFAULT_GENRE_VOCAB, **settings.tagging.genre_vocab}
    mood_vocab = {**DEFAULT_MOOD_VOCAB, **settings.tagging.mood_vocab}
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
                mood_vocab=mood_vocab,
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

