# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pluggable audio analysis: provider protocols, Camelot, energy, orchestration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from selecta.db import Database, TrackStatus

if TYPE_CHECKING:
    from selecta.config import Settings

_log = logging.getLogger(__name__)

__all__ = [
    "AnalysisResult",
    "Analyzer",
    "AudioSource",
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
    "energy_from_arousal",
]


# --- Result types -------------------------------------------------------


@dataclass(frozen=True)
class KeyResult:
    key: str
    camelot: str | None


@dataclass(frozen=True)
class HighLevel:
    genre: str | None = None
    mood: str | None = None
    danceability: float | None = None
    aggressive: float | None = None  # mood_aggressive positive probability, 0..1
    arousal: float | None = None  # emoMusic arousal regression, 1..9
    loudness_db: float | None = None  # RMS dBFS of the whole track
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


# --- The unit of work handed to every backend ---------------------------

# (path, sample_rate or None for the decoder's default) -> mono samples.
Loader = Callable[[Path, "int | None"], Any]


def _essentia_loader(path: Path, rate: int | None) -> Any:  # pragma: no cover - needs essentia
    from selecta.analyze.essentia_backend import load_audio

    return load_audio(path, rate)


class AudioSource:
    """One track, decoded at most once per sample rate.

    Backends that need samples call :meth:`samples`; backends that shell out to
    another tool (keyfinder-cli) use :attr:`path` instead. Two backends asking
    for the same rate share a single decode — tempo and Essentia key detection
    both want the decoder's native rate, so they cost one load between them.

    The cache is deliberately scoped to a single track and dropped by
    :meth:`release`: decoded audio is tens of megabytes, so holding more than
    one track's worth at a time is what turns a long library into a swap storm.
    """

    def __init__(self, path: Path, *, loader: Loader = _essentia_loader) -> None:
        self.path = path
        self._loader = loader
        self._samples: dict[int | None, Any] = {}

    def samples(self, rate: int | None = None) -> Any:
        """Mono samples at ``rate`` (``None`` = the decoder's native rate)."""
        if rate not in self._samples:
            self._samples[rate] = self._loader(self.path, rate)
        return self._samples[rate]

    def release(self) -> None:
        """Drop every decoded copy. Called once the track has been analyzed."""
        self._samples.clear()


# --- Backend protocols --------------------------------------------------


class TempoProvider(Protocol):
    def tempo(self, audio: AudioSource) -> float: ...


class KeyProvider(Protocol):
    def key(self, audio: AudioSource) -> KeyResult: ...


class HighLevelProvider(Protocol):
    def high_level(self, audio: AudioSource) -> HighLevel: ...


# --- Camelot conversion -------------------------------------------------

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


# --- Energy composite (documented in docs/analysis.md) ------------------


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def compute_energy(
    *,
    bpm: float | None = None,
    loudness_db: float | None = None,
    danceability: float | None = None,
    aggressive: float | None = None,
) -> int:
    """Genre-anchored 1–5 energy: a soft pop song ≈ 1, hard techno/DnB ≈ 5.

    Loudness alone can't separate those (everything modern is mastered loud),
    so tempo and the mood_aggressive probability carry most of the weight,
    with loudness normalized to the club window (−16…−4 dBFS) as a tiebreak.
    Each input is 0..1-normalized then weighted; missing inputs drop out and
    the remaining weights renormalize. The score maps onto 1–5 via fixed
    thresholds tuned to those anchors.
    """
    components: list[tuple[float, float]] = []  # (value0to1, weight)
    if bpm is not None:
        components.append((_clamp01((bpm - 85.0) / 90.0), 0.35))  # 85 → 0, 175+ → 1
    if aggressive is not None:
        components.append((_clamp01(aggressive), 0.30))
    if danceability is not None:
        components.append((_clamp01(danceability), 0.20))
    if loudness_db is not None:
        components.append((_clamp01((loudness_db + 16.0) / 12.0), 0.15))

    if not components:
        return 1
    total_weight = sum(w for _, w in components)
    score = sum(v * w for v, w in components) / total_weight  # 0..1
    for threshold, energy in ((0.22, 1), (0.38, 2), (0.54, 3), (0.70, 4)):
        if score <= threshold:
            return energy
    return 5


def energy_from_arousal(arousal: float) -> int:
    """Map the emoMusic arousal regression (1-9) linearly onto 1-5 stars.

    Plain linear binning (boundaries at arousal 2/4/6/8) — deliberately
    uncalibrated so the model's raw opinion is visible; rescale later if the
    library's distribution warrants it.
    """
    return max(1, min(5, 1 + int((arousal - 1.0) / 2.0 + 0.5)))


# --- Composed analyzer --------------------------------------------------


@dataclass
class Analyzer:
    """Composes backends. Any provider may be ``None`` (that feature disabled)."""

    version: str
    tempo: TempoProvider | None = None
    key: KeyProvider | None = None
    high_level: HighLevelProvider | None = None

    def analyze(self, path: Path) -> AnalysisResult:
        audio = AudioSource(path)
        try:
            return self._analyze(audio)
        finally:
            # Never carry one track's decoded audio into the next.
            audio.release()

    def _analyze(self, audio: AudioSource) -> AnalysisResult:
        bpm = self.tempo.tempo(audio) if self.tempo is not None else None
        key_result = self.key.key(audio) if self.key is not None else None
        high = self.high_level.high_level(audio) if self.high_level is not None else None
        # Energy is composed here: a backend-supplied value wins, then the
        # arousal model, then the ingredient composite (needs BPM from the
        # tempo provider, so it cannot live inside the high-level backend).
        energy: int | None = None
        if high is not None:
            if high.energy is not None:
                energy = high.energy
            elif high.arousal is not None:
                energy = energy_from_arousal(high.arousal)
            else:
                energy = compute_energy(
                    bpm=bpm,
                    loudness_db=high.loudness_db,
                    danceability=high.danceability,
                    aggressive=high.aggressive,
                )
        return AnalysisResult(
            analyzer_version=self.version,
            bpm=bpm,
            key=key_result.key if key_result else None,
            camelot=key_result.camelot if key_result else None,
            energy=energy,
            genre=high.genre if high else None,
            mood=high.mood if high else None,
            danceability=high.danceability if high else None,
        )


# --- Orchestration ------------------------------------------------------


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

    def key(self, audio: AudioSource) -> KeyResult:
        from selecta.analyze.keyfinder_backend import KeyfinderError

        try:
            return self._primary.key(audio)
        except KeyfinderError as exc:
            if not self._warned:
                _log.warning(
                    "keyfinder-cli failed (%s); falling back to Essentia key detection", exc
                )
                self._warned = True
            if self._fallback is None:
                self._fallback = self._fallback_factory()
            return self._fallback.key(audio)


def _essentia_key_factory() -> KeyProvider:
    from selecta.analyze.essentia_backend import EssentiaKey

    return EssentiaKey()


def build_analyzer(settings: Settings, *, models_dir: Path) -> Analyzer:
    """Compose the default analyzer from config.

    Backend classes are imported lazily so this returns without importing
    Essentia when a feature is disabled; the heavy import only happens when the
    corresponding provider actually runs. A missing keyfinder-cli never sinks
    the run: key detection falls back to Essentia.
    """
    wanted = settings.analysis
    tempo: TempoProvider | None = None
    key: KeyProvider | None = None
    high_level: HighLevelProvider | None = None

    if wanted.bpm:
        from selecta.analyze.essentia_backend import EssentiaTempo

        tempo = EssentiaTempo()
    if wanted.key:
        if wanted.key_backend == "keyfinder":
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
    if wanted.genre or wanted.mood or wanted.energy:
        from selecta.analyze.essentia_backend import EssentiaModels

        high_level = EssentiaModels(models_dir)

    return Analyzer(version=wanted.analyzer_version, tempo=tempo, key=key, high_level=high_level)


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
    pending = db.tracks_needing_analysis(analyzer.version)
    if pending:
        _log.info("analyzing %d track(s) (analyzer v%s)", len(pending), analyzer.version)
    for track in pending:
        try:
            result = analyzer.analyze(Path(track.filepath))
        except Exception as exc:  # noqa: BLE001 - one bad file must not abort the batch
            _log.error("analysis failed for track %d (%s): %s",
                       track.id, track.filepath, exc)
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
        _log.debug(
            "analyzed %s - %s: bpm=%s key=%s energy=%s genre=%s",
            track.artist, track.title, result.bpm, result.camelot,
            result.energy, result.genre,
        )
        summary.analyzed += 1
    return summary
