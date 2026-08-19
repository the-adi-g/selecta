# SPDX-License-Identifier: AGPL-3.0-or-later
"""Download, checksum-verify, and cache the Essentia model files."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen

from selecta.hashing import hash_bytes

_log = logging.getLogger(__name__)

__all__ = [
    "AROUSAL_MODEL",
    "EMBEDDING_MODEL",
    "GENRE_METADATA",
    "GENRE_MODEL",
    "DANCEABILITY_MODEL",
    "MOOD_MODELS",
    "MUSICNN_EMBEDDING_MODEL",
    "ModelSpec",
    "ModelCacheError",
    "REQUIRED_MODELS",
    "ensure_model",
    "ensure_models",
]

Fetcher = Callable[[str], bytes]

_ZOO = "https://essentia.upf.edu/models"

# Logical model keys (referenced by the Essentia backend).
EMBEDDING_MODEL = "effnet_embeddings"
MUSICNN_EMBEDDING_MODEL = "musicnn_embeddings"
AROUSAL_MODEL = "arousal_valence"
GENRE_MODEL = "genre"
GENRE_METADATA = "genre_metadata"
DANCEABILITY_MODEL = "danceability"
# Binary mood heads we run; the positive class of each maps onto the DJ mood
# vocabulary in docs/analysis.md (happy→Uplifting, party/aggressive→Peak,
# relaxed→Chill, sad→Deep, acoustic→Organic).
MOOD_MODELS: tuple[str, ...] = (
    "mood_happy",
    "mood_party",
    "mood_aggressive",
    "mood_relaxed",
    "mood_sad",
    "mood_acoustic",
)


class ModelCacheError(RuntimeError):
    """Raised when a model cannot be fetched or fails checksum verification."""


@dataclass(frozen=True)
class ModelSpec:
    name: str
    filename: str
    url: str
    sha256: str  # empty string => verification skipped


def _head_url(family: str, filename: str) -> str:
    return f"{_ZOO}/classification-heads/{family}/{filename}"


def _mood_spec(family: str, sha256: str) -> ModelSpec:
    filename = f"{family}-discogs-effnet-1.pb"
    return ModelSpec(name=family, filename=filename, url=_head_url(family, filename), sha256=sha256)


# Checksums verified by download from the model zoo (2026-06).
_MOOD_SHA = {
    "mood_happy": "de322aee7f4da29ecbd149c86e7964bd6fabe41ca85698a0be40a39d49e88633",
    "mood_party": "bbd773a27002978179dd6fc5ffb75b7c41e6a7e412b5c5254d51a025e5b9373e",
    "mood_aggressive": "7705284e3a67f23f04d3f2fd75e18a82c0e70db8875b7b6f7061f2432de80858",
    "mood_relaxed": "2c5aa6666b58fe80429a2dc677a135e9995922889b5a399af87d1c15f0ebb71d",
    "mood_sad": "4865cba49968b6ec295db3e8af6b4a7bb506b1a646628b9f07ee9910d52df82c",
    "mood_acoustic": "96a48d403f52fe9047214437fe396dd2f46699da765c911cd6dfbd456a20f733",
}

REQUIRED_MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        name=EMBEDDING_MODEL,
        filename="discogs-effnet-bs64-1.pb",
        url=f"{_ZOO}/feature-extractors/discogs-effnet/discogs-effnet-bs64-1.pb",
        sha256="3ed9af50d5367c0b9c795b294b00e7599e4943244f4cbd376869f3bfc87721b1",
    ),
    ModelSpec(
        name=GENRE_MODEL,
        filename="genre_discogs400-discogs-effnet-1.pb",
        url=_head_url("genre_discogs400", "genre_discogs400-discogs-effnet-1.pb"),
        sha256="3885ba078a35249af94b8e5e4247689afac40deca4401a4bc888daf5a579c01c",
    ),
    ModelSpec(
        name=GENRE_METADATA,
        filename="genre_discogs400-discogs-effnet-1.json",
        url=_head_url("genre_discogs400", "genre_discogs400-discogs-effnet-1.json"),
        sha256="2d367319d9b782ffa10f69abf0e805b3ac4e10899025e5bdbaceda3919b243e0",
    ),
    ModelSpec(
        # The emotion head needs MusiCNN embeddings, not EffNet ones.
        name=MUSICNN_EMBEDDING_MODEL,
        filename="msd-musicnn-1.pb",
        url=f"{_ZOO}/feature-extractors/musicnn/msd-musicnn-1.pb",
        sha256="cdea0722bcee7f731286843f2233e3aa69887bb5c3e2dce011eff55f38d04f3e",
    ),
    ModelSpec(
        # Music-emotion regression (emoMusic dataset): outputs (valence, arousal)
        # on a 1-9 scale; arousal is the primary energy signal.
        name=AROUSAL_MODEL,
        filename="emomusic-msd-musicnn-2.pb",
        url=_head_url("emomusic", "emomusic-msd-musicnn-2.pb"),
        sha256="fcfb486510213b35e0a691975325f58170f648ad4a02d749bce790da13ded43b",
    ),
    ModelSpec(
        name=DANCEABILITY_MODEL,
        filename="danceability-discogs-effnet-1.pb",
        url=_head_url("danceability", "danceability-discogs-effnet-1.pb"),
        sha256="e1251f02cdc846445e2bc1fb3fe9963e32728c5c000e009188ae47c8963cb4c4",
    ),
    *(_mood_spec(family, _MOOD_SHA[family]) for family in MOOD_MODELS),
)


def _http_fetch(url: str) -> bytes:  # pragma: no cover - real network path
    with urlopen(url) as response:  # noqa: S310 - pinned https model-zoo URL
        data: bytes = response.read()
    return data


def ensure_model(models_dir: Path, spec: ModelSpec, *, fetch: Fetcher = _http_fetch) -> Path:
    """Return the cached path for a model, downloading + verifying it if absent.

    Idempotent: an already-cached file is returned without a network call.
    """
    models_dir.mkdir(parents=True, exist_ok=True)
    target = models_dir / spec.filename
    if target.exists():
        _log.debug("model %s already cached at %s", spec.name, target)
        return target

    _log.info("downloading model %s (%s)", spec.name, spec.url)
    data = fetch(spec.url)
    if spec.sha256:
        actual = hash_bytes(data)
        if actual != spec.sha256:
            raise ModelCacheError(
                f"model {spec.name} checksum mismatch: expected {spec.sha256}, got {actual}"
            )
    target.write_bytes(data)
    return target


def ensure_models(
    models_dir: Path,
    specs: tuple[ModelSpec, ...] = REQUIRED_MODELS,
    *,
    fetch: Fetcher = _http_fetch,
) -> dict[str, Path]:
    """Ensure every model in ``specs`` is cached; return name → path."""
    return {spec.name: ensure_model(models_dir, spec, fetch=fetch) for spec in specs}
