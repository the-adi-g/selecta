# SPDX-License-Identifier: AGPL-3.0-or-later
"""Content hashing — the backbone of the pipeline's idempotency (golden rule #6).

Hashing over *file content* (not path) means a track that is renamed, moved,
or re-downloaded to a different location is recognised as the same track, so it
is never re-analysed or duplicated. Shared by ``sync`` (track identity) and
``library`` (dedup).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

__all__ = ["hash_bytes", "hash_file"]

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
