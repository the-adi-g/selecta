# SPDX-License-Identifier: AGPL-3.0-or-later
"""Essentia backends: tempo, key, and the two-stage EffNet high-level models."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from selecta import install_hint
from selecta.analyze import AudioSource, HighLevel, KeyResult, camelot_for_key

__all__ = ["EssentiaError", "EssentiaKey", "EssentiaModels", "EssentiaTempo", "load_audio"]

# TensorFlow graph node names (from each model's model-zoo metadata JSON).
_EFFNET_EMBEDDINGS_OUTPUT = "PartitionedCall:1"
_GENRE_INPUT = "serving_default_model_Placeholder"
_GENRE_OUTPUT = "PartitionedCall:0"
_HEAD_INPUT = "model/Placeholder"  # 2-class mood/danceability heads
_HEAD_OUTPUT = "model/Softmax"
_MUSICNN_EMBEDDINGS_OUTPUT = "model/dense/BiasAdd"
_EMOTION_OUTPUT = "model/Identity"  # regression head: (valence, arousal), 1..9

_MODEL_SAMPLE_RATE = 16000


class EssentiaError(RuntimeError):
    """Raised when Essentia is unavailable or analysis fails."""


def _import_essentia_standard() -> Any:
    try:
        import essentia.standard as es
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise EssentiaError(
            "essentia-tensorflow is not installed. Install the analysis extra: "
            f"{install_hint('analysis')}"
        ) from exc
    return es


def load_audio(path: Path, rate: int | None = None) -> Any:  # pragma: no cover - needs essentia
    """Decode ``path`` to mono samples, at ``rate`` when given.

    The single decode entry point: :class:`~selecta.analyze.AudioSource` calls
    this and memoizes the result, so backends wanting the same rate for one
    track share a load instead of each running their own MonoLoader.
    """
    es = _import_essentia_standard()
    if rate is None:
        return es.MonoLoader(filename=str(path))()
    return es.MonoLoader(filename=str(path), sampleRate=rate)()


# --- Pure helpers (no Essentia) — unit-tested directly ------------------


def _genre_label_from_probs(
    probs: Sequence[float] | np.ndarray, classes: Sequence[str]
) -> str | None:
    """Pick the top Discogs genre label and return its DJ-relevant *style* token.

    Discogs-400 labels are ``Group---Style`` (e.g. ``Electronic---House``); the
    style after ``---`` is what the genre vocabulary (docs/analysis.md) maps, so
    return that. Vocabulary mapping itself happens at tag time.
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
    """Full-scale RMS of a [-1, 1] signal in dB (``-inf``-safe, floored at -90).

    Decoded tracks are tens of megabytes of float32. Upcasting the whole array
    to float64 and then materializing its square would hold ~4x the clip in
    memory to produce one number, so the sum of squares is accumulated in
    float64 by einsum without allocating anything proportional to the input.
    """
    arr = np.ravel(np.asarray(samples))
    if arr.size == 0:
        return -90.0
    sum_of_squares = float(np.einsum("i,i->", arr, arr, dtype=np.float64))
    rms = math.sqrt(sum_of_squares / arr.size)
    if rms <= 1e-9:
        return -90.0
    return max(-90.0, 20.0 * math.log10(rms))


def _mean_over_patches(predictions: Any) -> np.ndarray:
    """Reduce a (n_patches, n_classes) prediction array to (n_classes,) by mean."""
    arr = np.asarray(predictions, dtype=np.float64)
    return arr.mean(axis=0) if arr.ndim == 2 else arr


# --- Tempo + key --------------------------------------------------------


class EssentiaTempo:
    """:class:`~selecta.analyze.TempoProvider` using RhythmExtractor2013."""

    def tempo(self, audio: AudioSource) -> float:  # pragma: no cover - requires essentia
        es = _import_essentia_standard()
        bpm, *_ = es.RhythmExtractor2013(method="multifeature")(audio.samples())
        return float(bpm)


class EssentiaKey:
    """:class:`~selecta.analyze.KeyProvider` fallback using Essentia's KeyExtractor."""

    def key(self, audio: AudioSource) -> KeyResult:  # pragma: no cover - requires essentia
        es = _import_essentia_standard()
        key_name, scale, _strength = es.KeyExtractor()(audio.samples())
        key_str = f"{key_name} {scale}"
        return KeyResult(key=key_str, camelot=camelot_for_key(key_str))


# --- High-level MTG models (two-stage: shared embedding + per-feature heads) ---


class EssentiaModels:
    """:class:`~selecta.analyze.HighLevelProvider`: genre/mood/danceability/energy.

    Requires the cached MTG models (see :mod:`selecta.models_cache`). Mapping of
    raw model labels to the DJ-friendly controlled vocabulary happens at tag
    time; this provider returns the model's own labels plus a derived energy.
    """

    def __init__(self, models_dir: Path) -> None:
        self._models_dir = models_dir
        self._model_paths: dict[str, Path] | None = None
        self._genre_classes: list[str] | None = None
        # Loading a TensorFlow graph costs far more than running it — the EffNet
        # embedding model alone is ~85 MB of .pb to parse, and one track needs
        # eleven graphs (2 embedding extractors, genre, danceability, arousal,
        # 6 mood heads). Built once here and reused for every track since the
        # algorithms hold no per-input state.
        self._algorithms: dict[tuple[str, str, str], Any] = {}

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

    def high_level(self, audio: AudioSource) -> HighLevel:  # pragma: no cover - needs essentia
        es = _import_essentia_standard()
        models = self._ensure_models()
        samples = audio.samples(_MODEL_SAMPLE_RATE)

        loudness = self._loudness(samples)
        arousal = self._predict_arousal(es, models, samples)
        embeddings = self._embeddings(es, models, samples)
        if len(embeddings) == 0:
            # Clip too short for even one EffNet patch — the heads have nothing
            # to classify; the Analyzer derives energy from what we do have.
            return HighLevel(arousal=arousal, loudness_db=loudness)
        danceability = self._predict_danceability(es, models, embeddings)
        genre = self._predict_genre(es, models, embeddings)
        mood_scores = self._predict_mood_scores(es, models, embeddings)
        return HighLevel(
            genre=genre,
            mood=_mood_label_from_scores(mood_scores),
            danceability=danceability,
            aggressive=mood_scores.get("mood_aggressive"),
            arousal=arousal,
            loudness_db=loudness,
        )

    # -- Essentia-dependent inference (needs native models) ----------------- #

    def _algorithm(
        self, factory: Any, models: dict[str, Path], name: str, *, output: str, input_: str = ""
    ) -> Any:
        """Get-or-build a TensorFlow algorithm, memoized for the process's life.

        Keyed by (model, input node, output node) because one graph file can be
        read through more than one pair of nodes.
        """
        key = (name, input_, output)
        algorithm = self._algorithms.get(key)
        if algorithm is None:
            kwargs = {"graphFilename": str(models[name]), "output": output}
            if input_:
                kwargs["input"] = input_
            algorithm = factory(**kwargs)
            self._algorithms[key] = algorithm
        return algorithm

    def _embeddings(self, es: Any, models: dict[str, Path], audio: Any) -> Any:  # pragma: no cover
        from selecta.models_cache import EMBEDDING_MODEL

        extractor = self._algorithm(
            es.TensorflowPredictEffnetDiscogs,
            models,
            EMBEDDING_MODEL,
            output=_EFFNET_EMBEDDINGS_OUTPUT,
        )
        return extractor(audio)

    def _predict_genre(  # pragma: no cover
        self, es: Any, models: dict[str, Path], embeddings: Any
    ) -> str | None:
        from selecta.models_cache import GENRE_MODEL

        predict = self._algorithm(
            es.TensorflowPredict2D, models, GENRE_MODEL,
            input_=_GENRE_INPUT, output=_GENRE_OUTPUT,
        )
        mean = _mean_over_patches(predict(embeddings))
        return _genre_label_from_probs(mean, self._genre_class_labels(models))

    def _predict_mood_scores(  # pragma: no cover
        self, es: Any, models: dict[str, Path], embeddings: Any
    ) -> dict[str, float]:
        from selecta.models_cache import MOOD_MODELS

        scores: dict[str, float] = {}
        for family in MOOD_MODELS:
            predict = self._algorithm(
                es.TensorflowPredict2D, models, family,
                input_=_HEAD_INPUT, output=_HEAD_OUTPUT,
            )
            scores[family] = _positive_prob(_mean_over_patches(predict(embeddings)))
        return scores

    def _predict_danceability(  # pragma: no cover
        self, es: Any, models: dict[str, Path], embeddings: Any
    ) -> float | None:
        from selecta.models_cache import DANCEABILITY_MODEL

        predict = self._algorithm(
            es.TensorflowPredict2D, models, DANCEABILITY_MODEL,
            input_=_HEAD_INPUT, output=_HEAD_OUTPUT,
        )
        return _positive_prob(_mean_over_patches(predict(embeddings)))

    def _predict_arousal(  # pragma: no cover
        self, es: Any, models: dict[str, Path], audio: Any
    ) -> float | None:
        """emoMusic arousal (1..9) — runs on MusiCNN embeddings, not EffNet ones."""
        from selecta.models_cache import AROUSAL_MODEL, MUSICNN_EMBEDDING_MODEL

        extractor = self._algorithm(
            es.TensorflowPredictMusiCNN,
            models,
            MUSICNN_EMBEDDING_MODEL,
            output=_MUSICNN_EMBEDDINGS_OUTPUT,
        )
        embeddings = extractor(audio)
        if len(embeddings) == 0:
            return None
        predict = self._algorithm(
            es.TensorflowPredict2D, models, AROUSAL_MODEL,
            input_=_HEAD_INPUT, output=_EMOTION_OUTPUT,
        )
        mean = _mean_over_patches(predict(embeddings))  # (valence, arousal)
        return float(mean[1]) if len(mean) == 2 else None

    def _loudness(self, audio: Any) -> float | None:  # pragma: no cover - trivial wrapper
        return _rms_dbfs(audio)
