"""Shared fixtures and fakes.

**No copyrighted audio is ever committed, downloaded, or fetched for tests**
(golden rule #2): clips are synthesised from tones + noise at runtime. **No
real network either** (golden rule #3): Spotify is a :class:`FakeSpotify`, and
sockseek is a :class:`FakeSockseek` runner that "downloads" synthetic clips.
"""

from __future__ import annotations

import csv
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from selecta.config import AppPaths, Secrets, Settings, Watchlist, WatchlistEntry
from selecta.pipeline import PipelineContext
from selecta.spotify import Playlist, SpotifyError, SpotifyTrack
from selecta.sync import installed_binary_path


def write_clip(path: Path, *, freq: float = 220.0, seconds: float = 1.0) -> Path:
    """Write a synthetic mono clip; the format follows the suffix (.flac/.wav)."""
    rate = 22050
    t = np.linspace(0.0, seconds, int(seconds * rate), endpoint=False)
    tone = 0.2 * np.sin(2 * np.pi * freq * t)
    noise = 0.02 * np.random.default_rng(0).standard_normal(t.shape)
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(path, (tone + noise).astype("float32"), rate)
    return path


@pytest.fixture
def make_clip(tmp_path: Path) -> Callable[..., Path]:
    """Factory: write a synthetic clip under tmp_path and return its path."""

    def _make(name: str = "clip.flac", *, freq: float = 220.0) -> Path:
        return write_clip(tmp_path / name, freq=freq)

    return _make


_IDS = iter(range(1, 1_000_000))


def track(
    title: str,
    *,
    artists: tuple[str, ...] = ("Artist",),
    spotify_id: str | None = None,
    isrc: str | None = None,
    album: str | None = "Album",
    duration_ms: int | None = 200_000,
) -> SpotifyTrack:
    """A Spotify track with sensible defaults and a unique id unless given."""
    return SpotifyTrack(
        spotify_id=spotify_id or f"sp{next(_IDS)}",
        artists=artists,
        title=title,
        album=album,
        duration_ms=duration_ms,
        isrc=isrc,
    )


class FakeSpotify:
    """In-memory :class:`~selecta.spotify.SpotifyAPI`."""

    def __init__(
        self,
        playlists: dict[str, Playlist] | None = None,
        tracks: dict[str, SpotifyTrack] | None = None,
        search: dict[str, SpotifyTrack] | None = None,
    ) -> None:
        self.playlists = playlists or {}
        self.tracks = tracks or {}
        self.results = search or {}

    def playlist(self, ref: str) -> Playlist:
        if ref not in self.playlists:
            raise SpotifyError(f"404 for {ref}")
        return self.playlists[ref]

    def track(self, ref: str) -> SpotifyTrack:
        if ref not in self.tracks:
            raise SpotifyError(f"404 for {ref}")
        return self.tracks[ref]

    def search(self, query: str) -> SpotifyTrack | None:
        return self.results.get(query)


def _arg(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


class FakeSockseek:
    """A runner standing in for sockseek.

    Reads the request CSV it was handed and, for every row whose title is not
    in ``missing``, writes a synthetic clip into the output dir and a ``Done``
    index row — keyed by the query values, exactly as sockseek v3.0.5 does.
    """

    def __init__(
        self,
        *,
        missing: set[str] | None = None,
        empty: set[str] | None = None,
        same_bytes: bool = False,
        suffix: str = ".flac",
        rc: int = 0,
    ) -> None:
        self.suffix = suffix
        self.missing = missing or set()
        self.empty = empty or set()
        self.same_bytes = same_bytes
        self.rc = rc
        self.calls: list[list[str]] = []
        self.requests: list[list[dict[str, str]]] = []
        self.config_seen: list[str | None] = []

    def __call__(self, argv: list[str], *, cwd: Path | None = None) -> int:
        self.calls.append(argv)
        output = Path(_arg(argv, "--output-dir"))
        index = Path(_arg(argv, "--index-path"))
        config = Path(_arg(argv, "--config")) if "--config" in argv else None
        seen = config.read_text(encoding="utf-8") if config and config.exists() else None
        self.config_seen.append(seen)
        with Path(argv[1]).open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.requests.append(rows)
        lines = ["filepath,artist,album,title,length,tracktype,state,failurereason"]
        for n, row in enumerate(rows):
            artist, title, album = row["Artist"], row["Title"], row["Album"]
            if title in self.missing:
                lines.append(f',"{artist}","{album}","{title}",{row["Length"] or -1},0,2,10')
                continue
            file = output / "_request" / f"{artist} - {title}{self.suffix}"
            if self.suffix == ".mp3":  # no encoder here: a bare frame header suffices
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"\xff\xfb\x90\x00" + bytes([n]) * 400)
            elif title in self.empty:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"")
            else:
                write_clip(file, freq=220.0 if self.same_bytes else 220.0 + 40 * n)
            rel = "./" + str(file.relative_to(index.parent)) if file.is_relative_to(
                index.parent
            ) else str(file)
            lines.append(f'"{rel}","{artist}","{album}","{title}",{row["Length"] or -1},0,1,0')
        index.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self.rc


def make_context(
    tmp_path: Path,
    *,
    playlists: dict[str, Playlist] | None = None,
    spotify: FakeSpotify | None = None,
    runner: FakeSockseek | None = None,
    secrets: Secrets | None = None,
) -> PipelineContext:
    """A pipeline context wired to fakes, with the sockseek binary 'installed'."""
    paths = AppPaths(config_dir=tmp_path / "config", data_dir=tmp_path / "data")
    binary = installed_binary_path(paths.bin_dir)
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"")
    api = spotify or FakeSpotify(playlists=playlists or {})
    return PipelineContext(
        paths=paths,
        settings=Settings.model_validate({"library": {"path": str(tmp_path / "lib")}}),
        secrets=secrets or Secrets(slsk_user="dj", slsk_pass="pw"),
        watchlist=Watchlist(entries=[WatchlistEntry(source=ref) for ref in api.playlists]),
        spotify=lambda _secrets: api,
        runner=runner or FakeSockseek(),
    )
