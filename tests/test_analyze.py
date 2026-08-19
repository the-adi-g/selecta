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
    AudioSource,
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
        def high_level(self, audio: AudioSource) -> HighLevel:
            # Composite ingredients scream 5, arousal says low -> arousal wins.
            return HighLevel(danceability=1.0, aggressive=1.0, arousal=2.5, loudness_db=-4.0)

    result = Analyzer(version="2", high_level=_High()).analyze(Path("x.flac"))
    assert result.energy == 2


def test_analyzer_composite_fallback_without_arousal() -> None:
    class _High:
        def high_level(self, audio: AudioSource) -> HighLevel:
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
    result = backend.key(AudioSource(Path("/x.flac")))
    assert result.key == "Am"
    assert result.camelot == "8A"


def test_keyfinder_empty_output_raises() -> None:
    backend = KeyfinderCliKey(runner=lambda _argv: "\n")
    with pytest.raises(KeyfinderError):
        backend.key(AudioSource(Path("/x.flac")))


def test_keyfinder_process_error_raises() -> None:
    def boom(_argv: list[str]) -> str:
        raise OSError("not found")

    with pytest.raises(KeyfinderError):
        KeyfinderCliKey(runner=boom).key(AudioSource(Path("/x.flac")))


# --------------------------------------------------------------------------- #
# Composed analyzer + orchestration (stub backends)
# --------------------------------------------------------------------------- #


class _StubTempo:
    def __init__(self, bpm: float = 128.0) -> None:
        self._bpm = bpm

    def tempo(self, audio: AudioSource) -> float:
        return self._bpm


class _StubKey:
    def key(self, audio: AudioSource) -> KeyResult:
        return KeyResult(key="Am", camelot="8A")


class _StubHigh:
    def high_level(self, audio: AudioSource) -> HighLevel:
        return HighLevel(genre="house", mood="energetic", danceability=0.8, energy=7)


def _stub_analyzer(version: str = "1") -> Analyzer:
    return Analyzer(version=version, tempo=_StubTempo(), key=_StubKey(), high_level=_StubHigh())


class _FailingKey:
    def __init__(self) -> None:
        self.calls = 0

    def key(self, audio: AudioSource) -> KeyResult:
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
        first = provider.key(AudioSource(Path("/x.flac")))
        second = provider.key(AudioSource(Path("/y.flac")))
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
        def tempo(self, audio: AudioSource) -> float:
            if audio.path.name == "b.flac":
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

    bpm = EssentiaTempo().tempo(AudioSource(synthetic_clip))
    assert bpm > 0  # plausible range only — never an exact value


@pytest.mark.native
@pytest.mark.skipif(not _HAS_ESSENTIA, reason="essentia-tensorflow not installed")
def test_essentia_high_level_on_synthetic_clip(make_clip, tmp_path: Path) -> None:
    """End-to-end two-stage models on a synthetic clip — plausible types/ranges only.

    The clip must be long enough for the EffNet model to emit ≥1 embedding patch.
    """
    from selecta.analyze.essentia_backend import EssentiaModels

    clip = make_clip("long.wav", seconds=15.0)
    high = EssentiaModels(tmp_path / "models").high_level(AudioSource(clip))
    assert high.genre is None or isinstance(high.genre, str)
    assert high.mood is None or isinstance(high.mood, str)
    assert high.danceability is None or 0.0 <= high.danceability <= 1.0
    assert high.energy is None  # energy is composed in the Analyzer, not here
    assert high.arousal is not None and 1.0 <= high.arousal <= 9.0
    assert high.loudness_db is not None and -90.0 <= high.loudness_db <= 0.0
    assert energy_from_arousal(high.arousal) in range(1, 6)


# --------------------------------------------------------------------------- #
# AudioSource: one decode per (track, rate), dropped between tracks
# --------------------------------------------------------------------------- #


def test_audio_source_decodes_once_per_rate() -> None:
    calls: list[tuple[Path, int | None]] = []

    def loader(path: Path, rate: int | None) -> str:
        calls.append((path, rate))
        return f"samples@{rate}"

    audio = AudioSource(Path("/x.flac"), loader=loader)
    assert audio.samples() == "samples@None"
    assert audio.samples() == "samples@None"  # memoized
    assert audio.samples(16000) == "samples@16000"
    assert audio.samples(16000) == "samples@16000"
    # Two rates requested, twice each -> exactly two decodes.
    assert calls == [(Path("/x.flac"), None), (Path("/x.flac"), 16000)]


def test_audio_source_release_frees_and_allows_reload() -> None:
    calls: list[int | None] = []

    def loader(_path: Path, rate: int | None) -> str:
        calls.append(rate)
        return "samples"

    audio = AudioSource(Path("/x.flac"), loader=loader)
    audio.samples()
    audio.release()
    audio.samples()
    assert calls == [None, None]  # released, so decoded again


def test_analyzer_hands_every_backend_the_same_source() -> None:
    """Backends must share one AudioSource so a shared rate costs one decode."""
    seen: list[AudioSource] = []

    class _Recorder:
        def tempo(self, audio: AudioSource) -> float:
            seen.append(audio)
            return 120.0

        def key(self, audio: AudioSource) -> KeyResult:
            seen.append(audio)
            return KeyResult(key="Am", camelot="8A")

        def high_level(self, audio: AudioSource) -> HighLevel:
            seen.append(audio)
            return HighLevel()

    recorder = _Recorder()
    Analyzer(version="1", tempo=recorder, key=recorder, high_level=recorder).analyze(
        Path("/x.flac")
    )
    assert len(seen) == 3
    assert seen[0] is seen[1] is seen[2]
    assert seen[0].path == Path("/x.flac")


def test_analyzer_releases_audio_even_when_a_backend_raises() -> None:
    released: list[bool] = []

    class _Boom:
        def tempo(self, audio: AudioSource) -> float:
            # Prime the cache, then fail — the finally must still clear it.
            audio._samples[None] = "decoded"
            released.append(True)
            raise RuntimeError("decode error")

    analyzer = Analyzer(version="1", tempo=_Boom())
    captured: list[AudioSource] = []
    original = AudioSource.release

    def spy(self: AudioSource) -> None:
        captured.append(self)
        original(self)

    AudioSource.release = spy  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError):
            analyzer.analyze(Path("/x.flac"))
    finally:
        AudioSource.release = original  # type: ignore[method-assign]
    assert released == [True]
    assert captured and captured[0]._samples == {}


# --------------------------------------------------------------------------- #
# EssentiaModels builds each TensorFlow graph exactly once
# --------------------------------------------------------------------------- #


class _FakeAlgorithm:
    """Stands in for a configured Essentia TensorFlow algorithm."""

    def __init__(self, result: object) -> None:
        self._result = result

    def __call__(self, _input: object) -> object:
        return self._result


class _FakeEssentia:
    """A fake ``essentia.standard`` that records every algorithm construction.

    Constructing one of these is what costs real time — the EffNet graph alone
    is ~85 MB of protobuf — so the test asserts on *builds*, not on calls.
    """

    def __init__(self) -> None:
        self.builds: list[tuple[str, str]] = []

    def _record(self, result: object, **kwargs: str) -> _FakeAlgorithm:
        self.builds.append((Path(kwargs["graphFilename"]).name, kwargs["output"]))
        return _FakeAlgorithm(result)

    def TensorflowPredictEffnetDiscogs(self, **kw: str) -> _FakeAlgorithm:  # noqa: N802
        import numpy as np

        return self._record(np.zeros((3, 8)), **kw)

    def TensorflowPredictMusiCNN(self, **kw: str) -> _FakeAlgorithm:  # noqa: N802
        import numpy as np

        return self._record(np.zeros((3, 4)), **kw)

    def TensorflowPredict2D(self, **kw: str) -> _FakeAlgorithm:  # noqa: N802
        import numpy as np

        from selecta.analyze.essentia_backend import (
            _EMOTION_OUTPUT,
            _GENRE_OUTPUT,
        )

        if kw["output"] == _EMOTION_OUTPUT:
            result = np.array([[4.0, 7.0]])  # (valence, arousal)
        elif kw["output"] == _GENRE_OUTPUT:
            result = np.array([[0.1, 0.9]])  # second class wins
        else:
            result = np.array([[0.7, 0.3]])  # 2-class head, positive first
        return self._record(result, **kw)


@pytest.fixture
def fake_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeEssentia:
    """Wire EssentiaModels to a fake engine and on-disk placeholder model files."""
    import json

    from selecta.analyze import essentia_backend
    from selecta.models_cache import GENRE_METADATA, REQUIRED_MODELS

    paths: dict[str, Path] = {}
    for spec in REQUIRED_MODELS:
        target = tmp_path / spec.filename
        if spec.name == GENRE_METADATA:
            target.write_text(
                json.dumps({"classes": ["Electronic---House", "Electronic---Techno"]}),
                encoding="utf-8",
            )
        else:
            target.write_bytes(b"")
        paths[spec.name] = target

    fake = _FakeEssentia()
    monkeypatch.setattr(essentia_backend, "_import_essentia_standard", lambda: fake)
    monkeypatch.setattr(
        essentia_backend.EssentiaModels, "_ensure_models", lambda self: paths
    )
    return fake


def test_high_level_builds_eleven_graphs_for_the_first_track(
    fake_models: _FakeEssentia, tmp_path: Path
) -> None:
    import numpy as np

    from selecta.analyze.essentia_backend import EssentiaModels

    audio = AudioSource(tmp_path / "a.flac", loader=lambda _p, _r: np.zeros(1000))
    result = EssentiaModels(tmp_path).high_level(audio)

    # 2 embedding extractors + genre + danceability + arousal + 6 mood heads.
    assert len(fake_models.builds) == 11
    assert result.genre == "Techno"
    assert result.arousal == 7.0


def test_high_level_reuses_graphs_across_tracks(
    fake_models: _FakeEssentia, tmp_path: Path
) -> None:
    """The whole point: analyzing N tracks must not re-parse N x 11 graphs."""
    import numpy as np

    from selecta.analyze.essentia_backend import EssentiaModels

    provider = EssentiaModels(tmp_path)
    for name in ("a.flac", "b.flac", "c.flac"):
        audio = AudioSource(tmp_path / name, loader=lambda _p, _r: np.zeros(1000))
        provider.high_level(audio)

    assert len(fake_models.builds) == 11, "graphs must be built once, not once per track"
    assert len(set(fake_models.builds)) == 11, "each (model, output) pair is distinct"


def test_separate_providers_do_not_share_graphs(
    fake_models: _FakeEssentia, tmp_path: Path
) -> None:
    """The cache is per-instance, so nothing leaks between configurations."""
    import numpy as np

    from selecta.analyze.essentia_backend import EssentiaModels

    for _ in range(2):
        audio = AudioSource(tmp_path / "a.flac", loader=lambda _p, _r: np.zeros(1000))
        EssentiaModels(tmp_path).high_level(audio)
    assert len(fake_models.builds) == 22
