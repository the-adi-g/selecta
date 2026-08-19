# SPDX-License-Identifier: AGPL-3.0-or-later
"""Musical key via the keyfinder-cli subprocess (GPL tool; never imported)."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable

from selecta.analyze import AudioSource, KeyResult, camelot_for_key

__all__ = ["KeyfinderCliKey", "KeyfinderError"]

KEYFINDER_BINARY = "keyfinder-cli"

# A runner takes argv and returns the process stdout (text).
Runner = Callable[[list[str]], str]


class KeyfinderError(RuntimeError):
    """Raised when keyfinder-cli is unavailable or returns no usable key."""


def _subprocess_runner(argv: list[str]) -> str:
    completed = subprocess.run(  # noqa: S603 - fixed binary, path from our pipeline
        argv, check=True, capture_output=True, text=True
    )
    return completed.stdout


class KeyfinderCliKey:
    """:class:`~selecta.analyze.KeyProvider` backed by keyfinder-cli."""

    def __init__(self, binary: str = KEYFINDER_BINARY, runner: Runner = _subprocess_runner) -> None:
        self._binary = binary
        self._runner = runner

    def available(self) -> bool:
        return shutil.which(self._binary) is not None

    def key(self, audio: AudioSource) -> KeyResult:
        # A subprocess needs a filename, not samples — this backend is the reason
        # AudioSource exposes .path alongside .samples().
        path = audio.path
        try:
            raw = self._runner([self._binary, str(path)])
        except (subprocess.CalledProcessError, OSError) as exc:
            raise KeyfinderError(f"keyfinder-cli failed for {path}: {exc}") from exc
        key_str = raw.strip().splitlines()[0].strip() if raw.strip() else ""
        if not key_str:
            raise KeyfinderError(f"keyfinder-cli returned no key for {path}")
        return KeyResult(key=key_str, camelot=camelot_for_key(key_str))
