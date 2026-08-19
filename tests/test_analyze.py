"""Phase 5: Camelot conversion, energy formula, backends, and orchestration.

Essentia is not required for the core suite — the heavy backend is exercised
only by an opt-in ``native`` test when the library happens to be installed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from selecta.analyze import (
    Analyzer,
    FallbackKeyProvider,
    HighLevel,
    KeyResult,
    analyze_tracks,
    build_analyzer,
    camelot_for_key,
    compute_energy,
    energy_from_arousal,
)
from selecta.analyze.keyfinder_backend import KeyfinderCliKey, KeyfinderError
from selecta.db import Database, TrackStatus
from selecta.models_cache import ModelCacheError, ModelSpec, ensure_model

# --------------------------------------------------------------------------- #
# Camelot conversion
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("C", "8B"),
        ("C major", "8B"),
        ("Am", "8A"),
        ("A minor", "8A"),
        ("F#m", "11A"),
        ("Gb", "2B"),  # enharmonic of F#
        ("Bbm", "3A"),  # Bb -> A#
        ("C# minor", "12A"),
        ("Dm", "7A"),
        ("Eb", "5B"),  # Eb -> D#
    ],
)
def test_camelot_known_keys(text: str, expected: str) -> None:
    assert camelot_for_key(text) == expected


def test_camelot_enharmonic_equivalence() -> None:
    # Different backends spell the same pitch differently; both must agree.
    assert camelot_for_key("Gb") == camelot_for_key("F#")
    assert camelot_for_key("Bbm") == camelot_for_key("A#m")


@pytest.mark.parametrize("garbage", ["", "  ", "H", "not a key", "Zminor"])
def test_camelot_rejects_garbage(garbage: str) -> None:
    assert camelot_for_key(garbage) is None


# --------------------------------------------------------------------------- #
# Energy formula
# --------------------------------------------------------------------------- #


def test_energy_bounds() -> None:
    assert compute_energy(loudness_db=-60.0) == 1
    assert compute_energy() == 1  # no inputs -> floor
    assert compute_energy(bpm=175, aggressive=1.0, danceability=1.0, loudness_db=-4.0) == 5


def test_energy_genre_anchors() -> None:
    # Soft pop ≈ 1-2, chill house ≈ 3, peak house ≈ 4, hard techno / DnB = 5.
    soft_pop = compute_energy(bpm=100, aggressive=0.05, danceability=0.6, loudness_db=-9)
    chill_house = compute_energy(bpm=122, aggressive=0.15, danceability=0.85, loudness_db=-8)
    peak_house = compute_energy(bpm=128, aggressive=0.45, danceability=0.95, loudness_db=-6.5)
    hard_techno = compute_energy(bpm=142, aggressive=0.85, danceability=0.95, loudness_db=-5)
    dnb = compute_energy(bpm=174, aggressive=0.8, danceability=0.85, loudness_db=-6)
    assert soft_pop <= 2
    assert chill_house == 3
    assert peak_house == 4
    assert hard_techno == 5 and dnb == 5


def test_energy_from_arousal_linear_bins() -> None:
    # Linear 1-9 -> 1-5: boundaries at arousal 2/4/6/8, clamped outside range.
    assert energy_from_arousal(1.0) == 1
    assert energy_from_arousal(1.9) == 1
    assert energy_from_arousal(2.1) == 2
    assert energy_from_arousal(5.0) == 3
    assert energy_from_arousal(7.9) == 4
    assert energy_from_arousal(8.2) == 5
    assert energy_from_arousal(9.0) == 5
    assert energy_from_arousal(0.0) == 1  # out-of-range input clamps
    assert energy_from_arousal(12.0) == 5


def test_analyzer_prefers_arousal_over_composite() -> None:
    class _High:
        def high_level(self, path: Path) -> HighLevel:
            # Composite ingredients scream 5, arousal says low -> arousal wins.
            return HighLevel(danceability=1.0, aggressive=1.0, arousal=2.5, loudness_db=-4.0)

    result = Analyzer(version="2", high_level=_High()).analyze(Path("x.flac"))
    assert result.energy == 2


def test_analyzer_composite_fallback_without_arousal() -> None:
    class _High:
        def high_level(self, path: Path) -> HighLevel:
            return HighLevel(danceability=1.0, aggressive=1.0, loudness_db=-4.0)

    result = Analyzer(version="2", high_level=_High()).analyze(Path("x.flac"))
    assert result.energy == 5


def test_energy_renormalizes_missing_components() -> None:
    # aggressive alone at 1.0 should still reach the top of the scale.
    assert compute_energy(aggressive=1.0) == 5


# --------------------------------------------------------------------------- #
# keyfinder-cli backend (subprocess mocked)
# --------------------------------------------------------------------------- #


def test_keyfinder_parses_and_converts() -> None:
    backend = KeyfinderCliKey(runner=lambda _argv: "Am\n")
    result = backend.key(Path("/x.flac"))
    assert result.key == "Am"
    assert result.camelot == "8A"


def test_keyfinder_empty_output_raises() -> None:
    backend = KeyfinderCliKey(runner=lambda _argv: "\n")
    with pytest.raises(KeyfinderError):
        backend.key(Path("/x.flac"))


def test_keyfinder_process_error_raises() -> None:
    def boom(_argv: list[str]) -> str:
        raise OSError("not found")

    with pytest.raises(KeyfinderError):
        KeyfinderCliKey(runner=boom).key(Path("/x.flac"))


# --------------------------------------------------------------------------- #
# Composed analyzer + orchestration (stub backends)
# --------------------------------------------------------------------------- #


class _StubTempo:
    def __init__(self, bpm: float = 128.0) -> None:
        self._bpm = bpm

    def tempo(self, path: Path) -> float:
        return self._bpm


class _StubKey:
    def key(self, path: Path) -> KeyResult:
        return KeyResult(key="Am", camelot="8A")


class _StubHigh:
    def high_level(self, path: Path) -> HighLevel:
        return HighLevel(genre="house", mood="energetic", danceability=0.8, energy=7)


def _stub_analyzer(version: str = "1") -> Analyzer:
    return Analyzer(version=version, tempo=_StubTempo(), key=_StubKey(), high_level=_StubHigh())


class _FailingKey:
    def __init__(self) -> None:
        self.calls = 0

    def key(self, path: Path) -> KeyResult:
        self.calls += 1
        raise KeyfinderError("keyfinder-cli exploded")


def test_fallback_key_provider_on_error(caplog: pytest.LogCaptureFixture) -> None:
    primary = _FailingKey()
    factory_calls: list[int] = []

    def factory() -> _StubKey:
        factory_calls.append(1)
        return _StubKey()

    provider = FallbackKeyProvider(primary, factory)
    with caplog.at_level("WARNING"):
        first = provider.key(Path("/x.flac"))
        second = provider.key(Path("/y.flac"))
    assert first.camelot == "8A" and second.camelot == "8A"
    assert primary.calls == 2  # primary consulted each time
    assert factory_calls == [1]  # fallback built once, memoized
    warnings = [r for r in caplog.records if "falling back" in r.message]
    assert len(warnings) == 1  # warned once, not per track


def test_build_analyzer_falls_back_when_keyfinder_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from selecta.config import Settings

    monkeypatch.setattr("shutil.which", lambda _name: None)  # keyfinder-cli absent
    monkeypatch.setattr("selecta.analyze._essentia_key_factory", lambda: _StubKey())
    settings = Settings.model_validate(
        {
            "library": {"path": str(tmp_path)},
            "analysis": {"bpm": False, "genre": False, "mood": False, "energy": False},
        }
    )
    with caplog.at_level("WARNING"):
        analyzer = build_analyzer(settings, models_dir=tmp_path)
    assert isinstance(analyzer.key, _StubKey)  # straight to Essentia, no wrapper
    assert any("keyfinder-cli not found" in r.message for r in caplog.records)


def test_build_analyzer_wraps_available_keyfinder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from selecta.config import Settings

    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/keyfinder-cli")
    settings = Settings.model_validate(
        {
            "library": {"path": str(tmp_path)},
            "analysis": {"bpm": False, "genre": False, "mood": False, "energy": False},
        }
    )
    analyzer = build_analyzer(settings, models_dir=tmp_path)
    assert isinstance(analyzer.key, FallbackKeyProvider)


def test_analyzer_composes_all_fields() -> None:
    result = _stub_analyzer().analyze(Path("/x.flac"))
    assert result.bpm == 128.0
    assert result.camelot == "8A"
    assert result.genre == "house" and result.energy == 7


def test_analyzer_disabled_feature_is_none() -> None:
    analyzer = Analyzer(version="1", tempo=_StubTempo(), key=None, high_level=None)
    result = analyzer.analyze(Path("/x.flac"))
    assert result.bpm == 128.0
    assert result.key is None and result.genre is None


def test_analyze_tracks_writes_and_transitions(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    tid = db.upsert_track(content_hash="h", filepath=str(tmp_path / "a.flac"))
    summary = analyze_tracks(db, _stub_analyzer())
    assert summary.analyzed == 1 and summary.failed == 0
    track = db.get_track(tid)
    assert track is not None and track.status == TrackStatus.ANALYZED.value
    analysis = db.get_analysis(tid)
    assert analysis is not None and analysis.bpm == 128.0 and analysis.camelot == "8A"


def test_analyze_tracks_skips_up_to_date(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    db.upsert_track(content_hash="h", filepath=str(tmp_path / "a.flac"))
    analyze_tracks(db, _stub_analyzer(version="1"))
    again = analyze_tracks(db, _stub_analyzer(version="1"))
    assert again.analyzed == 0  # nothing stale


def test_analyze_tracks_reruns_on_version_bump(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    db.upsert_track(content_hash="h", filepath=str(tmp_path / "a.flac"))
    analyze_tracks(db, _stub_analyzer(version="1"))
    bumped = analyze_tracks(db, _stub_analyzer(version="2"))
    assert bumped.analyzed == 1


def test_analyze_tracks_records_failures(tmp_path: Path) -> None:
    db = Database.open(":memory:")
    good = db.upsert_track(content_hash="g", filepath=str(tmp_path / "g.flac"))
    bad = db.upsert_track(content_hash="b", filepath=str(tmp_path / "b.flac"))

    class _FlakyTempo:
        def tempo(self, path: Path) -> float:
            if "b.flac" in str(path):
                raise RuntimeError("decode error")
            return 120.0

    analyzer = Analyzer(version="1", tempo=_FlakyTempo())
    summary = analyze_tracks(db, analyzer)
    assert summary.analyzed == 1 and summary.failed == 1
    assert db.get_track(good).status == TrackStatus.ANALYZED.value  # type: ignore[union-attr]
    assert db.get_track(bad).status == TrackStatus.DOWNLOADED.value  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# Model cache (download mocked)
# --------------------------------------------------------------------------- #


def _spec(sha: str = "") -> ModelSpec:
    return ModelSpec(name="m", filename="m.pb", url="https://example/m.pb", sha256=sha)


def test_ensure_model_downloads_and_caches(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return b"MODELDATA"

    path = ensure_model(tmp_path, _spec(), fetch=fetch)
    assert path.read_bytes() == b"MODELDATA"
    ensure_model(tmp_path, _spec(), fetch=fetch)  # cached
    assert len(calls) == 1


def test_ensure_model_checksum_mismatch_raises(tmp_path: Path) -> None:
    with pytest.raises(ModelCacheError):
        ensure_model(tmp_path, _spec(sha="0" * 64), fetch=lambda _u: b"X")


# --------------------------------------------------------------------------- #
# High-level model reduction/label helpers (pure — no Essentia needed)
# --------------------------------------------------------------------------- #

from selecta.analyze.essentia_backend import (  # noqa: E402 - after the heavy-import note
    _genre_label_from_probs,
    _mean_over_patches,
    _mood_label_from_scores,
    _positive_prob,
    _rms_dbfs,
)


def test_genre_label_takes_top_style_after_separator() -> None:
    classes = ["Electronic---Ambient", "Electronic---House", "Rock---Indie Rock"]
    # House is the top probability -> return the style token after '---'.
    assert _genre_label_from_probs([0.1, 0.8, 0.1], classes) == "House"


def test_genre_label_handles_label_without_separator() -> None:
    assert _genre_label_from_probs([0.9, 0.1], ["Jazz", "Blues"]) == "Jazz"


def test_genre_label_empty_inputs() -> None:
    assert _genre_label_from_probs([], ["A"]) is None
    assert _genre_label_from_probs([0.5], []) is None


def test_mood_winner_strips_prefix() -> None:
    scores = {"mood_happy": 0.2, "mood_party": 0.9, "mood_sad": 0.1}
    assert _mood_label_from_scores(scores) == "party"


def test_mood_winner_empty() -> None:
    assert _mood_label_from_scores({}) is None


def test_positive_prob_is_first_class() -> None:
    assert _positive_prob([0.73, 0.27]) == pytest.approx(0.73)
    assert _positive_prob([]) == 0.0


def test_rms_dbfs_ranges() -> None:
    import numpy as np

    assert _rms_dbfs(np.zeros(1000)) == -90.0  # silence floors
    full = _rms_dbfs(np.ones(1000))  # constant full-scale -> ~0 dBFS
    assert -1.0 < full <= 0.0


def test_mean_over_patches_reduces_axis0() -> None:
    import numpy as np

    out = _mean_over_patches(np.array([[0.0, 1.0], [1.0, 0.0]]))
    assert out.tolist() == [0.5, 0.5]


def test_loudness_feeds_energy_composite() -> None:
    # A loud, danceable track should land somewhere valid on the 1-5 scale.
    energy = compute_energy(loudness_db=_rms_dbfs([0.5] * 1000), danceability=0.9)
    assert 1 <= energy <= 5


# --------------------------------------------------------------------------- #
# Real Essentia on a synthetic clip (opt-in; skipped unless installed)
# --------------------------------------------------------------------------- #

_HAS_ESSENTIA = importlib.util.find_spec("essentia") is not None


@pytest.mark.native
@pytest.mark.skipif(not _HAS_ESSENTIA, reason="essentia-tensorflow not installed")
def test_essentia_tempo_on_synthetic_clip(synthetic_clip: Path) -> None:
    from selecta.analyze.essentia_backend import EssentiaTempo

    bpm = EssentiaTempo().tempo(synthetic_clip)
    assert bpm > 0  # plausible range only — never an exact value


@pytest.mark.native
@pytest.mark.skipif(not _HAS_ESSENTIA, reason="essentia-tensorflow not installed")
def test_essentia_high_level_on_synthetic_clip(make_clip, tmp_path: Path) -> None:
    """End-to-end two-stage models on a synthetic clip — plausible types/ranges only.

    The clip must be long enough for the EffNet model to emit ≥1 embedding patch.
    """
    from selecta.analyze.essentia_backend import EssentiaModels

    clip = make_clip("long.wav", seconds=15.0)
    high = EssentiaModels(tmp_path / "models").high_level(clip)
    assert high.genre is None or isinstance(high.genre, str)
    assert high.mood is None or isinstance(high.mood, str)
    assert high.danceability is None or 0.0 <= high.danceability <= 1.0
    assert high.energy is None  # energy is composed in the Analyzer, not here
    assert high.arousal is not None and 1.0 <= high.arousal <= 9.0
    assert high.loudness_db is not None and -90.0 <= high.loudness_db <= 0.0
    assert energy_from_arousal(high.arousal) in range(1, 6)
