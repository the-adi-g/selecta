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
| Rating (energy 1–10 → 1–5★) | `POPM` | `RATING` (0–100) | `rate` | Rating |
| Comment (`From <playlists>`) | `COMM` | `COMMENT` | `©cmt` | Comments |
| Genre | `TCON` | `GENRE` | `©gen` | Genre |
| Grouping (mood) | `GRP1` | `GROUPING` | `©grp` | Grouping |

**Design choices (one home per fact — nothing is duplicated across fields):**

- The **Camelot code** (e.g. `8A`) goes in the key field so the rekordbox Key
  column sorts harmonically. (The musical spelling, e.g. `Am`, stays in the
  database only.)
- **Energy** becomes the star rating: 1–2 → ★, 3–4 → ★★, 5–6 → ★★★,
  7–8 → ★★★★, 9–10 → ★★★★★. The full 1–10 value is kept in the database.
- The **comment** carries only the source playlists (`From Bamboo set
  skeleton, desi x electronic`) — rekordbox Intelligent Playlists can filter
  Comments but not Grouping, so this is what makes per-playlist smart crates
  possible.
- **Grouping** carries the mood word (Peak/Chill/Deep/…).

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
After changing the vocab or tag layout, `selecta tag --refresh` re-writes every
file without re-analyzing audio — follow it with **Reload Tags** in rekordbox.

### Volume / gain

selecta never alters audio ­— no normalization, no transcoding beyond WAV→FLAC.
Loudness matching is rekordbox's job: enable **Auto Gain** (Preferences →
Analysis: analyze gain; and on the CDJ/mixer side, Auto Gain uses the analyzed
value) and every track plays at matched loudness without touching the files.
Destructive normalization would re-encode lossy files and change content
hashes, breaking idempotency — deliberately avoided.

### Cue points

Hot cues live in rekordbox's database, not in file tags, so selecta cannot set
them via tagging. Two options: set them manually in rekordbox (they survive
selecta re-runs untouched), or — a planned feature (see `FUTURE.md`) —
selecta could compute cue candidates from its analysis (first beat, first
drop via the energy curve, outro start) and deliver them through a
`rekordbox.xml` collection export, which rekordbox can import including
POSITION marks.

### Export to a USB stick (CDJs)

1. Format the stick **FAT32** (safest across CDJ generations; exFAT works on
   CDJ-3000/newer). On macOS: Disk Utility → Erase → MS-DOS (FAT) with MBR.
2. In rekordbox, make sure the library is analyzed (waveforms/grids) and your
   playlists/Intelligent Playlists are set up.
3. Plug the stick in — it appears under **Devices**. Drag playlists onto it,
   or use the **Sync Manager** to select which playlists stay synced.
4. rekordbox writes the audio, its database, waveforms, grids, hot cues, and
   all tag metadata to the stick. Eject via rekordbox.

Repeat step 3 after each selecta run + Reload Tags; Sync Manager makes it
one click.
