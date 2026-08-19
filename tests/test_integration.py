"""Phase 11: end-to-end run with sync mocked, real ingest → dedup → tag.

sldl is mocked to drop a synthetic FLAC into the download area (golden rules #2,
#3: no real audio, no network). Ingest, dedup, and tag run for real. Analysis
uses a stub backend because Essentia/model downloads are unavailable offline and
forbidden in tests — the orchestration and DB/disk end-state are what we assert.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import mutagen
import numpy as np
import soundfile as sf

from selecta.analyze import Analyzer, AudioSource, HighLevel, KeyResult, analyze_tracks
from selecta.config import Secrets, Settings, WatchlistEntry
from selecta.db import Database, TrackStatus
from selecta.library import dedup, ingest_tracks
from selecta.sync import run_sync
from selecta.tag import tag_tracks


class _StubKey:
    def key(self, audio: AudioSource) -> KeyResult:
        return KeyResult(key="Am", camelot="8A")


class _StubHigh:
    def high_level(self, audio: AudioSource) -> HighLevel:
        return HighLevel(genre="deep house", mood="party", danceability=0.8, energy=7)


class _StubTempo:
    def tempo(self, audio: AudioSource) -> float:
        return 124.0


def _write_flac(path: Path) -> None:
    sr = 22050
    t = np.linspace(0, 1.0, sr, endpoint=False)
    sf.write(path, (0.2 * np.sin(2 * np.pi * 220 * t)).astype("float32"), sr)


def _flac_runner(track_name: str) -> Callable[..., int]:
    """A fake sldl that drops a real synthetic FLAC and writes the index."""

    def runner(argv: list[str], *, cwd=None) -> int:
        output_dir = Path(argv[argv.index("--output-dir") + 1])
        index_path = Path(argv[argv.index("--index-path") + 1])
        output_dir.mkdir(parents=True, exist_ok=True)
        _write_flac(output_dir / track_name)
        index_path.write_text(
            f"filepath,artist,title,state\n{track_name},Bicep,Glue,Downloaded\n",
            encoding="utf-8",
        )
        return 0

    return runner

def test_full_run_sync_mocked(tmp_path: Path) -> None:
    library = tmp_path / "library"
    settings = Settings.model_validate({"library": {"path": str(library)}})
    db = Database.open(tmp_path / "pipeline.db")
    entries = [WatchlistEntry(source="spotify://p1", name="Inbox")]

    # 1) sync (mocked sldl) -> a downloaded track pointing into the library area.
    run_sync(
        db,
        settings=settings,
        entries=entries,
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=library,
        work_dir=tmp_path / "work",
        runner=_flac_runner("raw.flac"),
    )
    assert len(db.tracks_by_status(TrackStatus.DOWNLOADED)) == 1

    # 2) ingest -> laid out per name_format.
    ingest = ingest_tracks(db, settings)
    assert ingest.ingested == 1
    track = db.tracks_by_status(TrackStatus.DOWNLOADED)[0]
    assert Path(track.filepath) == library / "Bicep - Glue.flac"
    assert Path(track.filepath).exists()

    # 3) dedup -> nothing to collapse (single track).
    dresult = dedup(db)
    assert dresult.removed == []

    # 4) analyze (stub backend) -> analysis row + status advance.
    analyzer = Analyzer(version="1", tempo=_StubTempo(), key=_StubKey(), high_level=_StubHigh())
    asummary = analyze_tracks(db, analyzer)
    assert asummary.analyzed == 1
    analysis = db.get_analysis(track.id)
    assert analysis is not None and analysis.camelot == "8A" and analysis.bpm == 124.0

    # 5) tag -> file on disk carries the rekordbox-readable tags.
    tsummary = tag_tracks(db, settings)
    assert tsummary.tagged == 1
    final = db.get_track(track.id)
    assert final is not None and final.status == TrackStatus.TAGGED.value

    audio = mutagen.File(track.filepath)
    assert audio["BPM"] == ["124"]
    assert audio["INITIALKEY"] == ["8A"]  # camelot in the key field
    assert audio["GENRE"] == ["House"]  # vocab-mapped from "deep house"
    assert audio["GROUPING"] == ["Peak"]  # mood; playlists ride in the comment
    assert audio["COMMENT"] == ["From Inbox"]

    # 6) re-running the back half does no redundant work (idempotent).
    assert analyze_tracks(db, analyzer).analyzed == 0
    assert tag_tracks(db, settings).tagged == 0


def test_rerun_sync_is_idempotent(tmp_path: Path) -> None:
    library = tmp_path / "library"
    settings = Settings.model_validate({"library": {"path": str(library)}})
    db = Database.open(":memory:")
    entries = [WatchlistEntry(source="spotify://p1")]
    common = dict(
        settings=settings,
        entries=entries,
        secrets=Secrets(),
        binary=tmp_path / "sldl",
        output_dir=library,
        work_dir=tmp_path / "work",
        runner=_flac_runner("raw.flac"),
    )

    run_sync(db, **common)
    ingest_tracks(db, settings)
    run_sync(db, **common)  # same content -> same hash after ingest
    ingest_tracks(db, settings)
    assert db.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
