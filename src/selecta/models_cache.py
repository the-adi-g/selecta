# SPDX-License-Identifier: AGPL-3.0-or-later
"""Essentia pretrained-model cache (PRD §5.2, §10 Phase 5).

The MTG pretrained models (genre/mood/danceability) are **fetched at runtime**,
checksum-verified, and cached — never committed (golden rule re: model cache).
Network access goes through an injectable fetcher so tests stay offline.

.. note::
   The model URLs and SHA-256 checksums below are placeholders that must be
   filled in from the Essentia model zoo before the analysis backend is usable
   (flagged in the README). They are centralised here so updating a model is a
   one-line change.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen

from selecta.hashing import hash_bytes

__all__ = ["ModelSpec", "ModelCacheError", "REQUIRED_MODELS", "ensure_model", "ensure_models"]

Fetcher = Callable[[str], bytes]


class ModelCacheError(RuntimeError):
    """Raised when a model cannot be fetched or fails checksum verification."""


@dataclass(frozen=True)
class ModelSpec:
    name: str
    filename: str
    url: str
    sha256: str  # empty string => verification skipped (placeholder; see note above)


# VERIFY: real model-zoo URLs + checksums must be supplied before analysis works.
REQUIRED_MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        name="genre_discogs",
        filename="genre_discogs400-discogs-effnet-1.pb",
        url="https://essentia.upf.edu/models/PLACEHOLDER/genre_discogs400.pb",
        sha256="",
    ),
    ModelSpec(
        name="mood",
        filename="mood_acoustic-discogs-effnet-1.pb",
        url="https://essentia.upf.edu/models/PLACEHOLDER/mood_acoustic.pb",
        sha256="",
    ),
    ModelSpec(
        name="danceability",
        filename="danceability-discogs-effnet-1.pb",
        url="https://essentia.upf.edu/models/PLACEHOLDER/danceability.pb",
        sha256="",
    ),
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
        return target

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
