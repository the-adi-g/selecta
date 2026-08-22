# SPDX-License-Identifier: AGPL-3.0-or-later
"""Download, checksum-verify, and cache the Essentia model files."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen

from selecta.hashing import write_verified

_log = logging.getLogger(__name__)

__all__ = [
    "EMBEDDING_MODEL",
    "GENRE_METADATA",
    "GENRE_MODEL",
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
GENRE_MODEL = "genre"
GENRE_METADATA = "genre_metadata"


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
    try:
        write_verified(target, data, expected_sha256=spec.sha256 or None)
    except ValueError as exc:
        raise ModelCacheError(f"model {spec.name} checksum mismatch: {exc}") from exc
    return target


def ensure_models(
    models_dir: Path,
    specs: tuple[ModelSpec, ...] = REQUIRED_MODELS,
    *,
    fetch: Fetcher = _http_fetch,
) -> dict[str, Path]:
    """Ensure every model in ``specs`` is cached; return name → path."""
    return {spec.name: ensure_model(models_dir, spec, fetch=fetch) for spec in specs}
