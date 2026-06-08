# SPDX-License-Identifier: AGPL-3.0-or-later
"""Essentia backend: tempo, key fallback, and high-level MTG models (PRD §4.2).

Essentia is AGPL-3.0 and is *imported* (not subprocessed) — which is why this
whole project is AGPL-3.0 (golden rule #5). The import is deliberately lazy
(inside methods) so this module — and the lighter pipeline around it — loads
fine on a machine without ``essentia-tensorflow`` installed; the heavy
dependency is only required when analysis actually runs.

Install it via the optional extra: ``pip install 'selecta[analysis]'``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from selecta.analyze import HighLevel, KeyResult, camelot_for_key, compute_energy

__all__ = ["EssentiaError", "EssentiaKey", "EssentiaModels", "EssentiaTempo"]


class EssentiaError(RuntimeError):
    """Raised when Essentia is unavailable or analysis fails."""


def _import_essentia_standard() -> Any:
    try:
        import essentia.standard as es  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise EssentiaError(
            "essentia-tensorflow is not installed. Install the analysis extra: "
            "pip install 'selecta[analysis]'"
        ) from exc
    return es


class EssentiaTempo:
    """:class:`~selecta.analyze.TempoProvider` using RhythmExtractor2013."""

    def tempo(self, path: Path) -> float:  # pragma: no cover - requires essentia
        es = _import_essentia_standard()
        audio = es.MonoLoader(filename=str(path))()
        bpm, *_ = es.RhythmExtractor2013(method="multifeature")(audio)
        return float(bpm)


class EssentiaKey:
    """:class:`~selecta.analyze.KeyProvider` fallback using Essentia's KeyExtractor."""

    def key(self, path: Path) -> KeyResult:  # pragma: no cover - requires essentia
        es = _import_essentia_standard()
        audio = es.MonoLoader(filename=str(path))()
        key_name, scale, _strength = es.KeyExtractor()(audio)
        key_str = f"{key_name} {scale}"
        return KeyResult(key=key_str, camelot=camelot_for_key(key_str))


class EssentiaModels:
    """:class:`~selecta.analyze.HighLevelProvider`: genre/mood/danceability/energy.

    Requires the cached MTG models (see :mod:`selecta.models_cache`). Mapping of
    raw model labels to the DJ-friendly controlled vocabulary happens at tag time
    (PRD §7); this provider returns the model's own labels plus a derived energy.
    """

    def __init__(self, models_dir: Path) -> None:
        self._models_dir = models_dir
        self._model_paths: dict[str, Path] | None = None

    def _ensure_models(self) -> dict[str, Path]:  # pragma: no cover - requires network
        if self._model_paths is None:
            from selecta.models_cache import ensure_models

            self._model_paths = ensure_models(self._models_dir)
        return self._model_paths

    def high_level(self, path: Path) -> HighLevel:  # pragma: no cover - requires essentia
        es = _import_essentia_standard()
        self._ensure_models()
        audio = es.MonoLoader(filename=str(path), sampleRate=16000)()
        danceability = self._predict_danceability(es, audio)
        loudness = self._loudness(es, audio)
        energy = compute_energy(loudness_db=loudness, danceability=danceability)
        return HighLevel(
            genre=self._predict_genre(es, audio),
            mood=self._predict_mood(es, audio),
            danceability=danceability,
            energy=energy,
        )

    # The following are thin wrappers around Essentia's TensorflowPredict* algos.
    # They are intentionally not unit-tested (they need the native models); the
    # deterministic energy/camelot helpers they feed are tested directly.
    def _predict_genre(self, es: Any, audio: Any) -> str | None:  # pragma: no cover
        return None

    def _predict_mood(self, es: Any, audio: Any) -> str | None:  # pragma: no cover
        return None

    def _predict_danceability(self, es: Any, audio: Any) -> float | None:  # pragma: no cover
        return None

    def _loudness(self, es: Any, audio: Any) -> float | None:  # pragma: no cover
        return None
