# SPDX-License-Identifier: AGPL-3.0-or-later
"""Streaming SHA-256 helpers."""

from __future__ import annotations

import hashlib
from pathlib import Path

__all__ = ["hash_bytes", "hash_file", "write_verified"]

_CHUNK = 1 << 20  # 1 MiB streaming reads keep large audio files off the heap.


def hash_file(path: Path | str) -> str:
    """Return the SHA-256 hex digest of a file's contents (streamed)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_bytes(data: bytes) -> str:
    """Return the SHA-256 hex digest of an in-memory blob."""
    return hashlib.sha256(data).hexdigest()


def write_verified(target: Path, data: bytes, *, expected_sha256: str | None = None) -> str:
    """Write ``data`` to ``target`` atomically, returning its digest.

    Writes to a sibling ``.part`` file and renames, because ``write_bytes``
    leaves a truncated file behind if the process dies mid-write — and callers
    treat "the file exists" as "the file is good", so a half-written model or
    binary would be trusted forever after.

    Raises :class:`ValueError` (before anything is renamed into place) when
    ``expected_sha256`` is given and does not match.
    """
    digest = hash_bytes(data)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError(f"expected sha256 {expected_sha256}, got {digest}")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    try:
        partial.write_bytes(data)
        partial.replace(target)  # atomic within one filesystem
    finally:
        partial.unlink(missing_ok=True)
    return digest
