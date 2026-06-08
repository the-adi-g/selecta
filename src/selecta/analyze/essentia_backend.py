# SPDX-License-Identifier: AGPL-3.0-or-later
"""Essentia backend: tempo, key fallback, and high-level MTG models (PRD §4.2).

Essentia is AGPL-3.0 and is *imported* (not subprocessed) — which is why this
whole project is AGPL-3.0 (golden rule #5). The import is deliberately lazy
(inside methods) so this module — and the lighter pipeline around it — loads
fine on a machine without ``essentia-tensorflow`` installed; the heavy
dependency is only required when analysis actually runs.

Install it via the optional extra: ``pip install 'selecta[analysis]'``.

The genre/mood/danceability models are two-stage: the shared Discogs-EffNet
model produces a 1280-d embedding per audio patch, and each lightweight head
classifies that embedding. We compute the embedding **once per file** and feed
every head, then reduce each head's per-patch predictions by mean. The pure
reduction/label-selection helpers are unit-tested directly; the Essentia calls
that produce the raw arrays are not (they need the native models).
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from selecta.analyze import HighLevel, KeyResult, camelot_for_key, compute_energy

__all__ = ["EssentiaError", "EssentiaKey", "EssentiaModels", "EssentiaTempo"]

# TensorFlow graph node names (from each model's model-zoo metadata JSON).
_EFFNET_EMBEDDINGS_OUTPUT = "PartitionedCall:1"
_GENRE_INPUT = "serving_default_model_Placeholder"
_GENRE_OUTPUT = "PartitionedCall:0"
_HEAD_INPUT = "model/Placeholder"  # 2-class mood/danceability heads
_HEAD_OUTPUT = "model/Softmax"

_MODEL_SAMPLE_RATE = 16000


class EssentiaError(RuntimeError):
    """Raised when Essentia is unavailable or analysis fails."""


def _import_essentia_standard() -> Any:
    try:
        import essentia.standard as es
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise EssentiaError(
            "essentia-tensorflow is not installed. Install the analysis extra: "
            "pip install 'selecta[analysis]'"
        ) from exc
    return es


# --------------------------------------------------------------------------- #
# Pure helpers (no Essentia) — unit-tested directly
# --------------------------------------------------------------------------- #


def _genre_label_from_probs(
    probs: Sequence[float] | np.ndarray, classes: Sequence[str]
) -> str | None:
    """Pick the top Discogs genre label and return its DJ-relevant *style* token.

    Discogs-400 labels are ``Group---Style`` (e.g. ``Electronic---House``); the
    style after ``---`` is what the genre vocabulary (docs/analysis.md) maps, so
    return that. Vocabulary mapping itself happens at tag time (§7).
    """
    if len(probs) == 0 or not classes:
        return None
    idx = int(np.argmax(np.asarray(probs)))
    if idx >= len(classes):
        return None
    label = classes[idx]
    return label.split("---")[-1].strip() or label


def _mood_label_from_scores(scores: dict[str, float]) -> str | None:
    """Given ``{mood_key: positive_probability}``, return the winning mood label.

    The ``mood_`` prefix is stripped so the result lands in the mood vocabulary
    (``happy``/``party``/``aggressive``/``relaxed``/``sad``/``acoustic``).
    """
    if not scores:
        return None
    best = max(scores, key=lambda k: scores[k])
    return best.removeprefix("mood_")


def _positive_prob(probs: Sequence[float] | np.ndarray) -> float:
    """Positive-class probability of a 2-class ``[positive, negative]`` softmax."""
    return float(probs[0]) if len(probs) else 0.0


def _rms_dbfs(samples: Sequence[float] | np.ndarray) -> float:
    """Full-scale RMS of a [-1, 1] signal in dB (``-inf``-safe, floored at -90)."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return -90.0
    rms = float(np.sqrt(np.mean(np.square(arr))))
    if rms <= 1e-9:
        return -90.0
    return max(-90.0, 20.0 * math.log10(rms))


def _mean_over_patches(predictions: Any) -> np.ndarray:
    """Reduce a (n_patches, n_classes) prediction array to (n_classes,) by mean."""
    arr = np.asarray(predictions, dtype=np.float64)
    return arr.mean(axis=0) if arr.ndim == 2 else arr


# --------------------------------------------------------------------------- #
# Tempo + key
# --------------------------------------------------------------------------- #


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


# --------------------------------------------------------------------------- #
# High-level MTG models (two-stage: shared embedding + per-feature heads)
# --------------------------------------------------------------------------- #


class EssentiaModels:
    """:class:`~selecta.analyze.HighLevelProvider`: genre/mood/danceability/energy.

    Requires the cached MTG models (see :mod:`selecta.models_cache`). Mapping of
    raw model labels to the DJ-friendly controlled vocabulary happens at tag time
    (PRD §7); this provider returns the model's own labels plus a derived energy.
    """

    def __init__(self, models_dir: Path) -> None:
        self._models_dir = models_dir
        self._model_paths: dict[str, Path] | None = None
        self._genre_classes: list[str] | None = None

    def _ensure_models(self) -> dict[str, Path]:  # pragma: no cover - requires network
        if self._model_paths is None:
            from selecta.models_cache import ensure_models

            self._model_paths = ensure_models(self._models_dir)
        return self._model_paths

    def _genre_class_labels(self, models: dict[str, Path]) -> list[str]:  # pragma: no cover
        if self._genre_classes is None:
            from selecta.models_cache import GENRE_METADATA

            meta = json.loads(models[GENRE_METADATA].read_text(encoding="utf-8"))
            self._genre_classes = list(meta.get("classes", []))
        return self._genre_classes

    def high_level(self, path: Path) -> HighLevel:  # pragma: no cover - requires essentia
        es = _import_essentia_standard()
        models = self._ensure_models()
        audio = es.MonoLoader(filename=str(path), sampleRate=_MODEL_SAMPLE_RATE)()

        loudness = self._loudness(audio)
        embeddings = self._embeddings(es, models, audio)
        if len(embeddings) == 0:
            # Clip too short for even one EffNet patch — the heads have nothing to
            # classify. Energy (from loudness) is still meaningful; the rest is None.
            return HighLevel(energy=compute_energy(loudness_db=loudness))
        danceability = self._predict_danceability(es, models, embeddings)
        genre = self._predict_genre(es, models, embeddings)
        mood = self._predict_mood(es, models, embeddings)
        energy = compute_energy(loudness_db=loudness, danceability=danceability)
        return HighLevel(genre=genre, mood=mood, danceability=danceability, energy=energy)

    # -- Essentia-dependent inference (needs native models) ----------------- #

    def _embeddings(self, es: Any, models: dict[str, Path], audio: Any) -> Any:  # pragma: no cover
        from selecta.models_cache import EMBEDDING_MODEL

        extractor = es.TensorflowPredictEffnetDiscogs(
            graphFilename=str(models[EMBEDDING_MODEL]),
            output=_EFFNET_EMBEDDINGS_OUTPUT,
        )
        return extractor(audio)

    def _predict_genre(  # pragma: no cover
        self, es: Any, models: dict[str, Path], embeddings: Any
    ) -> str | None:
        from selecta.models_cache import GENRE_MODEL

        predict = es.TensorflowPredict2D(
            graphFilename=str(models[GENRE_MODEL]), input=_GENRE_INPUT, output=_GENRE_OUTPUT
        )
        mean = _mean_over_patches(predict(embeddings))
        return _genre_label_from_probs(mean, self._genre_class_labels(models))

    def _predict_mood(  # pragma: no cover
        self, es: Any, models: dict[str, Path], embeddings: Any
    ) -> str | None:
        from selecta.models_cache import MOOD_MODELS

        scores: dict[str, float] = {}
        for family in MOOD_MODELS:
            predict = es.TensorflowPredict2D(
                graphFilename=str(models[family]), input=_HEAD_INPUT, output=_HEAD_OUTPUT
            )
            scores[family] = _positive_prob(_mean_over_patches(predict(embeddings)))
        return _mood_label_from_scores(scores)

    def _predict_danceability(  # pragma: no cover
        self, es: Any, models: dict[str, Path], embeddings: Any
    ) -> float | None:
        from selecta.models_cache import DANCEABILITY_MODEL

        predict = es.TensorflowPredict2D(
            graphFilename=str(models[DANCEABILITY_MODEL]), input=_HEAD_INPUT, output=_HEAD_OUTPUT
        )
        return _positive_prob(_mean_over_patches(predict(embeddings)))

    def _loudness(self, audio: Any) -> float | None:  # pragma: no cover - trivial wrapper
        return _rms_dbfs(audio)
