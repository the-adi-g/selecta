# Analysis: features, energy formula, vocabulary

selecta computes BPM, musical key (→ Camelot), energy, genre, and mood. Spotify
audio-features are **not** used (deprecated Nov 2024); every value comes from
local analysis of the audio.

## Backends (pluggable)

| Feature | Default backend | Notes |
|---|---|---|
| BPM | Essentia `RhythmExtractor2013` | `analysis.bpm` |
| Key | `keyfinder-cli` (subprocess) → Camelot | falls back to Essentia `KeyExtractor` automatically if missing |
| Genre / Mood / Danceability | Essentia MTG pretrained models | models fetched + cached on first run |
| Energy (1–10) | composite (below) | derived, not a model output |

Results are cached in SQLite keyed to the track's content hash and recomputed
only when `analysis.analyzer_version` changes.

### High-level models (two-stage)

Genre, mood, and danceability share one **Discogs-EffNet** embedding model
(`discogs-effnet-bs64`, fetched once) that turns 16 kHz audio into a 1280-d
embedding per patch; lightweight classification heads then map the embedding to
labels. Per-patch predictions are reduced by mean.

- **Genre** — `genre_discogs400` head (400 Discogs styles). The top label is
  `Group---Style` (e.g. `Electronic---House`); we keep the *style* token
  (`House`), which the controlled vocabulary below then maps.
- **Mood** — a set of binary heads (`mood_happy/party/aggressive/relaxed/sad/
  acoustic`); the head with the highest positive probability wins and its label
  feeds the mood vocabulary.
- **Danceability** — `danceability` head; the danceable-class probability (0..1)
  feeds the energy composite.

All heads are fetched + checksum-verified + cached on first analyze (see
`selecta.models_cache`). The models are **CC BY-NC-SA 4.0** (non-commercial) —
see `LICENSES.md`.

## Camelot conversion

Keys are normalized through enharmonic equivalents (Db→C#, Eb→D#, Gb→F#, Ab→G#,
Bb→A#) so different backends' spellings agree, then mapped to the Camelot wheel.
Examples: `C major → 8B`, `A minor → 8A`, `F#m → 11A`, `Bbm → 3A`. Unrecognised
input yields no Camelot code rather than a guess.

## Energy formula

Energy is an integer **1–10** from a weighted composite. Each input is
normalized to `0..1`, weighted, and any missing input drops out (the remaining
weights renormalize):

| Input | Normalization | Weight |
|---|---|---|
| Loudness (dB) | `(loudness_db + 60) / 60`, clamped | 0.5 |
| Danceability | already `0..1`, clamped | 0.3 |
| Spectral centroid (Hz) | `centroid / 8000`, clamped | 0.2 |

```
score  = Σ(value · weight) / Σ(weight present)        # 0..1
energy = clamp(round(1 + score · 9), 1, 10)
```

So `-60 dB` → energy 1, `0 dB` → energy 10. With no inputs available the energy
floors at 1. (Implemented in `selecta.analyze.compute_energy`.)

## Controlled vocabulary

Raw model labels are mapped to a small, DJ-friendly set before tagging — an
unknown label passes through unchanged rather than being dropped. Defaults
(extend via `tagging.genre_vocab` / `tagging.mood_vocab` in `settings.yaml`):

- **Genre:** deep/tech house → `House`; techno/minimal → `Techno`;
  drum and bass/jungle → `DnB`; ambient → `Ambient`; downtempo → `Downtempo`;
  disco, funk, trance, electro, breakbeat → `Breaks`.
- **Mood:** happy → `Uplifting`; party/aggressive/energetic → `Peak`;
  relaxed/calm → `Chill`; sad → `Deep`; acoustic → `Organic`.

## Where values land: the rekordbox tag mapping

selecta does **not** automate rekordbox — it has no headless import API on any
OS. The pipeline ends at tagged files on disk; importing them is a manual,
one-time-configured step.

Each feature is written into the field rekordbox reads and exposes as a sortable
column, in the correct container per format:

| Feature | mp3 (ID3v2.4) | flac/ogg (Vorbis) | m4a (MP4 atom) | rekordbox column |
|---|---|---|---|---|
| BPM | `TBPM` | `BPM` | `tmpo` | BPM |
| Key (Camelot) | `TKEY` | `INITIALKEY` | `----:com.apple.iTunes:initialkey` | Key |
| Comment (key + Camelot + energy) | `COMM` | `COMMENT` | `©cmt` | Comments |
| Genre | `TCON` | `GENRE` | `©gen` | Genre |
| Grouping (mood + source playlist) | `GRP1` | `GROUPING` | `©grp` | Grouping |

**Design choice:** the **Camelot code** (e.g. `8A`) goes in the key field so the
rekordbox Key column sorts harmonically. The musical key and energy travel in
the comment (`Key Am | Camelot 8A | Energy 7`). Energy has no native rekordbox
field, which is why it rides in Comments; mood has none either, so it rides in
Grouping alongside the source playlist name.

`.wav` has no tag container, so WAV is transcoded to FLAC on ingest (default on).

### One-time rekordbox setup (so it trusts your tags)

1. Open **rekordbox → Preferences**.
2. **Advanced → Analysis**: set key detection to **read from file tags** (or
   disable rekordbox's own key analysis) so it doesn't overwrite your Camelot.
3. Optionally enable reading BPM from tags rather than re-detecting.

### Import workflow

1. Get the tagged library folder onto the rekordbox machine (shared folder,
   Syncthing, or an external SSD — your choice; selecta doesn't sync it).
2. In rekordbox, **import the folder** (drag it into Collection).
3. Select the tracks → right-click → **Reload Tags**. This pulls in the BPM,
   Key/Camelot, Genre, Comments (energy), and Grouping (mood + playlist).
4. Sort/filter by Key for harmonic mixing, by Comments for energy, by Grouping
   for mood/playlist.

Re-running selecta and re-importing is safe: tagging is idempotent and replaces
only the mapped fields, leaving your cues/beatgrids and other metadata intact.
