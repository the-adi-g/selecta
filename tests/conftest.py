"""Shared fixtures.

The :func:`synthetic_clip` fixture generates a short audio clip at runtime.
**No copyrighted audio is ever committed, downloaded, or fetched for tests**
(golden rule #2) — clips are synthesised from tones + noise with numpy.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf


@pytest.fixture
def make_clip(tmp_path: Path) -> Callable[..., Path]:
    """Factory: write a synthetic mono clip and return its path.

    A steady tone plus light noise — enough for analysis backends to produce
    plausible (not exact) values without any real music.
    """

    def _make(
        name: str = "clip.wav",
        *,
        seconds: float = 2.0,
        sample_rate: int = 22050,
        freq: float = 220.0,
    ) -> Path:
        t = np.linspace(0.0, seconds, int(seconds * sample_rate), endpoint=False)
        tone = 0.2 * np.sin(2 * np.pi * freq * t)
        noise = 0.02 * np.random.default_rng(0).standard_normal(t.shape)
        samples = (tone + noise).astype("float32")
        path = tmp_path / name
        sf.write(path, samples, sample_rate)
        return path

    return _make


@pytest.fixture
def synthetic_clip(make_clip: Callable[..., Path]) -> Path:
    """A single ready-made synthetic clip."""
    return make_clip()
