# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pluggable audio analysis (PRD §4.2, §10 Phase 5).

The orchestrator depends only on three *protocols* — :class:`TempoProvider`,
:class:`KeyProvider`, :class:`HighLevelProvider` — so backends (Essentia,
keyfinder-cli, a future Mixed In Key) are swappable without touching this file.
The heavy Essentia import lives in ``essentia_backend`` and is never imported
here, keeping the orchestrator (and the test suite) light.

This module also owns the two deterministic, backend-independent pieces:

* :func:`camelot_for_key` — musical key → Camelot wheel code, via enharmonic
  normalization so different backends' spellings agree.
* :func:`compute_energy` — the documented 1–10 energy composite (see
  ``docs/analysis.md``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from selecta.db import Database, TrackStatus

if TYPE_CHECKING:
    from selecta.config import Settings

_log = logging.getLogger(__name__)

__all__ = [
    "AnalysisResult",
    "Analyzer",
    "AnalyzeSummary",
    "FallbackKeyProvider",
    "HighLevel",
    "HighLevelProvider",
    "KeyProvider",
    "KeyResult",
    "TempoProvider",
    "analyze_tracks",
    "build_analyzer",
    "camelot_for_key",
    "compute_energy",
]


# --------------------------------------------------------------------------- #
# Result types
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class KeyResult:
    key: str
    camelot: str | None


@dataclass(frozen=True)
class HighLevel:
    genre: str | None = None
    mood: str | None = None
    danceability: float | None = None
    energy: int | None = None


@dataclass(frozen=True)
class AnalysisResult:
    analyzer_version: str
    bpm: float | None = None
    key: str | None = None
    camelot: str | None = None
    energy: int | None = None
    genre: str | None = None
    mood: str | None = None
    danceability: float | None = None


# --------------------------------------------------------------------------- #
# Backend protocols
# --------------------------------------------------------------------------- #


@runtime_checkable
class TempoProvider(Protocol):
    def tempo(self, path: Path) -> float: ...


@runtime_checkable
class KeyProvider(Protocol):
    def key(self, path: Path) -> KeyResult: ...


@runtime_checkable
class HighLevelProvider(Protocol):
    def high_level(self, path: Path) -> HighLevel: ...


# --------------------------------------------------------------------------- #
# Camelot conversion
# --------------------------------------------------------------------------- #

# Flats normalized to their sharp enharmonic so both backends' spellings agree.
_ENHARMONIC = {
    "DB": "C#", "EB": "D#", "GB": "F#", "AB": "G#", "BB": "A#",
    "E#": "F", "B#": "C", "CB": "B", "FB": "E",
}

# (root, quality) -> Camelot code. Roots are sharp-spelled, upper-case.
_CAMELOT: dict[tuple[str, str], str] = {
    ("C", "major"): "8B", ("A", "minor"): "8A",
    ("G", "major"): "9B", ("E", "minor"): "9A",
    ("D", "major"): "10B", ("B", "minor"): "10A",
    ("A", "major"): "11B", ("F#", "minor"): "11A",
    ("E", "major"): "12B", ("C#", "minor"): "12A",
    ("B", "major"): "1B", ("G#", "minor"): "1A",
    ("F#", "major"): "2B", ("D#", "minor"): "2A",
    ("C#", "major"): "3B", ("A#", "minor"): "3A",
    ("G#", "major"): "4B", ("F", "minor"): "4A",
    ("D#", "major"): "5B", ("C", "minor"): "5A",
    ("A#", "major"): "6B", ("G", "minor"): "6A",
    ("F", "major"): "7B", ("D", "minor"): "7A",
}


def _parse_key(text: str) -> tuple[str, str] | None:
    """Parse 'Am', 'C# minor', 'Bb', 'F major' into a (root, quality) pair."""
    low = text.strip().lower().replace("♯", "#").replace("♭", "b")
    if not low:
        return None

    if "min" in low:  # covers "minor" and "min"
        quality = "minor"
        core = low.replace("minor", "").replace("min", "")
    elif "maj" in low:
        quality = "major"
        core = low.replace("major", "").replace("maj", "")
    elif low.endswith("m"):  # trailing 'm' (e.g. "am", "f#m") => minor
        quality = "minor"
        core = low[:-1]
    else:
        quality = "major"
        core = low

    core = core.strip().replace(" ", "")
    if not core or core[0].upper() not in "ABCDEFG":
        return None

    letter = core[0].upper()
    rest = core[1:]
    if rest[:1] in ("#", "s"):  # 's' is sometimes used for sharp
        accidental = "#"
    elif rest[:1] == "b":
        accidental = "b"
    else:
        accidental = ""
    return (_normalize_root(letter + accidental), quality)


def _normalize_root(root: str) -> str:
    up = root.upper()
    return _ENHARMONIC.get(up, up)


def camelot_for_key(text: str) -> str | None:
    """Convert a musical key string (any common spelling) to a Camelot code.

    Returns ``None`` for unrecognised input rather than guessing.
    """
    parsed = _parse_key(text)
    if parsed is None:
        return None
    return _CAMELOT.get(parsed)


# --------------------------------------------------------------------------- #
# Energy composite (documented in docs/analysis.md)
# --------------------------------------------------------------------------- #


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def compute_energy(
    *,
    loudness_db: float | None = None,
    danceability: float | None = None,
    spectral_centroid_hz: float | None = None,
) -> int:
    """Map a composite of loudness/danceability/brightness to an integer 1–10.

    Each input is normalized to 0..1 then weighted; missing inputs drop out and
    the remaining weights renormalize. The result is clamped to ``[1, 10]``.

    * loudness: ``-60 dB`` (silent) → 0, ``0 dB`` → 1.
    * danceability: already 0..1.
    * spectral centroid (brightness): ``0 Hz`` → 0, ``8000 Hz`` → 1.
    """
    components: list[tuple[float, float]] = []  # (value0to1, weight)
    if loudness_db is not None:
        components.append((_clamp01((loudness_db + 60.0) / 60.0), 0.5))
    if danceability is not None:
        components.append((_clamp01(danceability), 0.3))
    if spectral_centroid_hz is not None:
        components.append((_clamp01(spectral_centroid_hz / 8000.0), 0.2))

    if not components:
        return 1
    total_weight = sum(w for _, w in components)
    score = sum(v * w for v, w in components) / total_weight  # 0..1
    return max(1, min(10, round(1 + score * 9)))


# --------------------------------------------------------------------------- #
# Composed analyzer
# --------------------------------------------------------------------------- #


@dataclass
class Analyzer:
    """Composes backends. Any provider may be ``None`` (that feature disabled)."""

    version: str
    tempo: TempoProvider | None = None
    key: KeyProvider | None = None
    high_level: HighLevelProvider | None = None

    def analyze(self, path: Path) -> AnalysisResult:
        bpm = self.tempo.tempo(path) if self.tempo is not None else None
        key_result = self.key.key(path) if self.key is not None else None
        high = self.high_level.high_level(path) if self.high_level is not None else None
        return AnalysisResult(
            analyzer_version=self.version,
            bpm=bpm,
            key=key_result.key if key_result else None,
            camelot=key_result.camelot if key_result else None,
            energy=high.energy if high else None,
            genre=high.genre if high else None,
            mood=high.mood if high else None,
            danceability=high.danceability if high else None,
        )


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


class FallbackKeyProvider:
    """A :class:`KeyProvider` that tries a primary backend, then a fallback.

    The fallback is built lazily (and memoized) so its heavy import only
    happens if the primary actually fails; the first failure is logged once.
    """

    def __init__(self, primary: KeyProvider, fallback_factory: Callable[[], KeyProvider]) -> None:
        self._primary = primary
        self._fallback_factory = fallback_factory
        self._fallback: KeyProvider | None = None
        self._warned = False

    def key(self, path: Path) -> KeyResult:
        from selecta.analyze.keyfinder_backend import KeyfinderError

        try:
            return self._primary.key(path)
        except KeyfinderError as exc:
            if not self._warned:
                _log.warning(
                    "keyfinder-cli failed (%s); falling back to Essentia key detection", exc
                )
                self._warned = True
            if self._fallback is None:
                self._fallback = self._fallback_factory()
            return self._fallback.key(path)


def _essentia_key_factory() -> KeyProvider:
    from selecta.analyze.essentia_backend import EssentiaKey

    return EssentiaKey()


def build_analyzer(settings: Settings, *, models_dir: Path) -> Analyzer:
    """Compose the default analyzer from config (PRD §4.2 default composition).

    Backend classes are imported lazily so this returns without importing
    Essentia when a feature is disabled; the heavy import only happens when the
    corresponding provider actually runs. A missing keyfinder-cli never sinks
    the run: key detection falls back to Essentia.
    """
    a = settings.analysis
    tempo: TempoProvider | None = None
    key: KeyProvider | None = None
    high_level: HighLevelProvider | None = None

    if a.bpm:
        from selecta.analyze.essentia_backend import EssentiaTempo

        tempo = EssentiaTempo()
    if a.key:
        if a.key_backend == "keyfinder":
            from selecta.analyze.keyfinder_backend import KeyfinderCliKey

            keyfinder = KeyfinderCliKey()
            if keyfinder.available():
                key = FallbackKeyProvider(keyfinder, _essentia_key_factory)
            else:
                _log.warning(
                    "keyfinder-cli not found; using the Essentia key backend for this run"
                )
                key = _essentia_key_factory()
        else:
            key = _essentia_key_factory()
    if a.genre or a.mood or a.energy:
        from selecta.analyze.essentia_backend import EssentiaModels

        high_level = EssentiaModels(models_dir)

    return Analyzer(version=a.analyzer_version, tempo=tempo, key=key, high_level=high_level)


@dataclass
class AnalyzeSummary:
    analyzed: int = 0
    failed: int = 0
    failures: list[tuple[int, str]] = field(default_factory=list)


def analyze_tracks(db: Database, analyzer: Analyzer) -> AnalyzeSummary:
    """Analyze every track that is new or whose analysis predates the version.

    Resumable and idempotent: re-running only touches tracks selected by
    :meth:`Database.tracks_needing_analysis`. A failure on one track is recorded
    and the run continues.
    """
    summary = AnalyzeSummary()
    for track in db.tracks_needing_analysis(analyzer.version):
        try:
            result = analyzer.analyze(Path(track.filepath))
        except Exception as exc:  # noqa: BLE001 - one bad file must not abort the batch
            summary.failed += 1
            summary.failures.append((track.id, str(exc)))
            continue
        db.record_analysis(
            track.id,
            analyzer_version=result.analyzer_version,
            bpm=result.bpm,
            key=result.key,
            camelot=result.camelot,
            energy=result.energy,
            genre=result.genre,
            mood=result.mood,
            danceability=result.danceability,
        )
        db.set_status(track.id, TrackStatus.ANALYZED)
        summary.analyzed += 1
    return summary
