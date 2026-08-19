"""Streaming digests and atomic, verified writes.

These back every cached artifact: a model file or downloader binary that exists
is assumed good, so the write that puts it there must be all-or-nothing.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from selecta.hashing import hash_bytes, hash_file, write_verified


def test_hash_file_matches_hash_bytes(tmp_path: Path) -> None:
    payload = b"some audio bytes" * 1000
    target = tmp_path / "clip.flac"
    target.write_bytes(payload)
    assert hash_file(target) == hash_bytes(payload) == hashlib.sha256(payload).hexdigest()


def test_hash_file_streams_files_larger_than_one_chunk(tmp_path: Path) -> None:
    # Larger than the 1 MiB read chunk, so the loop runs more than once.
    payload = b"\x00\x01" * (1 << 20)
    target = tmp_path / "big.flac"
    target.write_bytes(payload)
    assert hash_file(target) == hash_bytes(payload)


def test_write_verified_writes_and_returns_the_digest(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "model.pb"
    digest = write_verified(target, b"model", expected_sha256=hash_bytes(b"model"))
    assert target.read_bytes() == b"model"
    assert digest == hash_bytes(b"model")


def test_write_verified_rejects_a_checksum_mismatch(tmp_path: Path) -> None:
    target = tmp_path / "model.pb"
    with pytest.raises(ValueError, match="expected sha256"):
        write_verified(target, b"tampered", expected_sha256=hash_bytes(b"original"))
    assert not target.exists(), "a bad payload must never land at the target path"


def test_write_verified_leaves_no_partial_file_behind(tmp_path: Path) -> None:
    target = tmp_path / "model.pb"
    write_verified(target, b"model")
    assert [p.name for p in tmp_path.iterdir()] == ["model.pb"]


def test_write_verified_replaces_an_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "model.pb"
    target.write_bytes(b"old")
    write_verified(target, b"new")
    assert target.read_bytes() == b"new"


def test_a_truncated_download_never_reaches_the_cache(tmp_path: Path) -> None:
    """The failure this guards: a half-written file that is trusted forever.

    Callers check only that the path exists before reusing it, so an interrupted
    write must not leave anything at that path.
    """
    from selecta.models_cache import ModelCacheError, ModelSpec, ensure_model

    spec = ModelSpec(
        name="genre", filename="genre.pb", url="https://example/genre.pb",
        sha256=hash_bytes(b"the whole model"),
    )
    with pytest.raises(ModelCacheError):
        ensure_model(tmp_path, spec, fetch=lambda _url: b"the whole mo")  # truncated

    assert not (tmp_path / "genre.pb").exists()
    assert list(tmp_path.iterdir()) == [], "no .part file may survive either"

    # The retry succeeds and is then reused without another fetch.
    ensure_model(tmp_path, spec, fetch=lambda _url: b"the whole model")
    assert (tmp_path / "genre.pb").read_bytes() == b"the whole model"

    def _must_not_fetch(_url: str) -> bytes:
        raise AssertionError("a cached model must not be re-downloaded")

    assert ensure_model(tmp_path, spec, fetch=_must_not_fetch) == tmp_path / "genre.pb"
