"""The Essentia model cache: fetch once, verify, reuse.

The models are hundreds of megabytes fetched from the MTG zoo at runtime and
never committed (golden rule #2), so every fetch here is injected — the suite
passes offline. Atomicity of the write itself is covered in test_hashing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from selecta.hashing import hash_bytes
from selecta.models_cache import (
    AROUSAL_MODEL,
    DANCEABILITY_MODEL,
    EMBEDDING_MODEL,
    GENRE_METADATA,
    GENRE_MODEL,
    MOOD_MODELS,
    MUSICNN_EMBEDDING_MODEL,
    REQUIRED_MODELS,
    ModelCacheError,
    ModelSpec,
    ensure_model,
    ensure_models,
)


def _spec(sha: str = "") -> ModelSpec:
    return ModelSpec(name="m", filename="m.pb", url="https://example/m.pb", sha256=sha)


def test_ensure_model_downloads_then_reuses_the_cache(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return b"MODELDATA"

    path = ensure_model(tmp_path, _spec(), fetch=fetch)
    assert path.read_bytes() == b"MODELDATA"
    ensure_model(tmp_path, _spec(), fetch=fetch)
    assert len(calls) == 1, "a cached model must not be re-downloaded"


def test_ensure_model_verifies_the_checksum(tmp_path: Path) -> None:
    with pytest.raises(ModelCacheError):
        ensure_model(tmp_path, _spec(sha="0" * 64), fetch=lambda _u: b"X")


def test_ensure_model_accepts_a_matching_checksum(tmp_path: Path) -> None:
    payload = b"MODELDATA"
    path = ensure_model(tmp_path, _spec(sha=hash_bytes(payload)), fetch=lambda _u: payload)
    assert path.read_bytes() == payload


def test_ensure_model_skips_verification_for_an_empty_checksum(tmp_path: Path) -> None:
    # An empty sha256 documents "unpinned", not "verify against nothing".
    assert ensure_model(tmp_path, _spec(sha=""), fetch=lambda _u: b"anything").exists()


def test_ensure_models_returns_every_name(tmp_path: Path) -> None:
    specs = (
        ModelSpec(name="a", filename="a.pb", url="https://e/a", sha256=""),
        ModelSpec(name="b", filename="b.pb", url="https://e/b", sha256=""),
    )
    resolved = ensure_models(tmp_path, specs, fetch=lambda _u: b"x")
    assert set(resolved) == {"a", "b"}
    assert all(path.exists() for path in resolved.values())


# --------------------------------------------------------------------------- #
# The pinned set the Essentia backend reaches for
# --------------------------------------------------------------------------- #


def test_every_model_the_backend_needs_is_pinned() -> None:
    """A backend asking for an unregistered model would KeyError mid-analysis."""
    registered = {spec.name for spec in REQUIRED_MODELS}
    needed = {
        EMBEDDING_MODEL, MUSICNN_EMBEDDING_MODEL, AROUSAL_MODEL,
        GENRE_MODEL, GENRE_METADATA, DANCEABILITY_MODEL, *MOOD_MODELS,
    }
    assert needed <= registered


def test_pinned_models_carry_checksums_and_unique_filenames() -> None:
    assert all(len(spec.sha256) == 64 for spec in REQUIRED_MODELS), "every model is pinned"
    filenames = [spec.filename for spec in REQUIRED_MODELS]
    assert len(set(filenames)) == len(filenames), "filenames key the cache; must be unique"
    names = [spec.name for spec in REQUIRED_MODELS]
    assert len(set(names)) == len(names)


def test_pinned_urls_are_https() -> None:
    assert all(spec.url.startswith("https://") for spec in REQUIRED_MODELS)
