# SPDX-License-Identifier: AGPL-3.0-or-later
"""Write Spotify metadata into a downloaded file's own tags.

Whatever a Soulseek peer tagged the file with is replaced by what Spotify says
the track is, so every file selecta owns reads the same in any player. The
Spotify track id rides along in a custom field: it is the strongest link back
from a file to the ledger row that asked for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ["SPOTIFY_ID_FIELD", "TagError", "TagValues", "read_spotify_id", "write_tags"]

# Field name for the Spotify track id: a TXXX description (ID3), or a Vorbis
# comment key (FLAC).
SPOTIFY_ID_FIELD = "SPOTIFY_TRACK_ID"


class TagError(RuntimeError):
    """The file's format has no tag container selecta writes."""


@dataclass(frozen=True)
class TagValues:
    artist: str
    title: str
    album: str | None = None
    isrc: str | None = None
    spotify_id: str | None = None


def write_tags(path: Path, values: TagValues) -> None:
    """Write ``values`` into ``path`` using the writer for its format."""
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        _write_mp3(path, values)
    elif suffix == ".flac":
        _write_flac(path, values)
    else:
        raise TagError(f"Unsupported format for tagging: {path.suffix!r}")


def read_spotify_id(path: Path) -> str | None:
    """The Spotify track id selecta wrote into ``path``, if any."""
    import mutagen
    from mutagen.id3 import ID3

    suffix = path.suffix.lower()
    try:
        if suffix == ".mp3":
            # Read the tag alone: the audio frames are irrelevant to an id.
            frame = ID3(path).get(f"TXXX:{SPOTIFY_ID_FIELD}")
            return str(frame.text[0]) if frame is not None and frame.text else None
        audio = mutagen.File(path)
    except Exception:
        return None
    if audio is None or audio.tags is None:
        return None
    values = audio.tags.get(SPOTIFY_ID_FIELD)
    return str(values[0]) if values else None


def _write_mp3(path: Path, values: TagValues) -> None:
    from mutagen.id3 import ID3, TALB, TIT2, TPE1, TSRC, TXXX, ID3NoHeaderError

    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    tags.setall("TPE1", [TPE1(encoding=3, text=values.artist)])
    tags.setall("TIT2", [TIT2(encoding=3, text=values.title)])
    if values.album:
        tags.setall("TALB", [TALB(encoding=3, text=values.album)])
    if values.isrc:
        tags.setall("TSRC", [TSRC(encoding=3, text=values.isrc)])
    if values.spotify_id:
        tags.setall(
            f"TXXX:{SPOTIFY_ID_FIELD}",
            [TXXX(encoding=3, desc=SPOTIFY_ID_FIELD, text=values.spotify_id)],
        )
    tags.save(path)


def _write_flac(path: Path, values: TagValues) -> None:
    from mutagen.flac import FLAC

    audio = FLAC(path)
    audio["ARTIST"] = values.artist
    audio["TITLE"] = values.title
    if values.album:
        audio["ALBUM"] = values.album
    if values.isrc:
        audio["ISRC"] = values.isrc
    if values.spotify_id:
        audio[SPOTIFY_ID_FIELD] = values.spotify_id
    audio.save()

