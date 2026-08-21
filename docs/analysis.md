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
| Energy (1–5) | Essentia emoMusic arousal model | model-predicted; falls back to a composite; doubles as the star rating |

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
  feeds the fallback energy composite.
- **Arousal** — the `emomusic` music-emotion regression head predicts
  `(valence, arousal)` on a 1–9 scale. It runs on a second, smaller embedding
  model (**MSD-MusiCNN**) rather than EffNet — the only feature that does.
  Arousal is the primary energy signal (below).

All heads are fetched + checksum-verified + cached on first analyze (see
`selecta.models_cache`). The models are **CC BY-NC-SA 4.0** (non-commercial) —
see `LICENSES.md`.

## Camelot conversion

Keys are normalized through enharmonic equivalents (Db→C#, Eb→D#, Gb→F#, Ab→G#,
Bb→A#) so different backends' spellings agree, then mapped to the Camelot wheel.
Examples: `C major → 8B`, `A minor → 8A`, `F#m → 11A`, `Bbm → 3A`. Unrecognised
input yields no Camelot code rather than a guess.

## Energy

Energy is an integer **1–5** — the same scale as the star rating written to
files. The primary source is the **emoMusic arousal model** (arousal is the
music-emotion-research term for perceived intensity — the dimension DJ "energy"
scales like Mixed In Key's are built on). The 1–9 arousal prediction maps
linearly onto 1–5 with bin boundaries at arousal 2/4/6/8
(`selecta.analyze.energy_from_arousal`). The mapping is deliberately
uncalibrated for now; rescale against the library's real distribution if it
clusters.

When the arousal model is unavailable, a transparent composite takes over
(`selecta.analyze.compute_energy`), anchored so a soft pop song ≈ 1 and hard
techno / intense drum'n'bass ≈ 5. Each input is normalized to `0..1`, weighted,
and any missing input drops out (the remaining weights renormalize):

| Input | Normalization | Weight |
|---|---|---|
| BPM | `(bpm − 85) / 90`, clamped (85 → 0, 175+ → 1) | 0.35 |
| Aggressiveness (`mood_aggressive` prob.) | already `0..1` | 0.30 |
| Danceability | already `0..1` | 0.20 |
| Loudness (dB) | `(loudness_db + 16) / 12`, clamped (club window −16…−4 dBFS) | 0.15 |

```
score  = Σ(value · weight) / Σ(weight present)        # 0..1
energy = 1 + one per threshold crossed at 0.22 / 0.38 / 0.54 / 0.70
```

Loudness gets the *smallest* weight on purpose: modern masters are all loud, so
it separates almost nothing. With no inputs at all the energy floors at 1.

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
| Rating (= energy, 1–5★) | `POPM` | `RATING` (0–100) | `rate` | Rating |
| Comment (`From <playlists>`) | `COMM` | `COMMENT` | `©cmt` | Comments |
| Genre | `TCON` | `GENRE` | `©gen` | Genre |
| Grouping (mood) | `GRP1` | `GROUPING` | `©grp` | Grouping |

**Design choices (one home per fact — nothing is duplicated across fields):**

- The **Camelot code** (e.g. `8A`) goes in the key field so the rekordbox Key
  column sorts harmonically. (The musical spelling, e.g. `Am`, stays in the
  database only.)
- **Energy** (1–5) *is* the star rating — one scale everywhere.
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

rekordbox has **no watch-folder or auto-import feature** — Pioneer has
declined the request repeatedly, since background analysis would compete with
playback. So the library is deliberately *one flat folder*: you re-drag it and
hit Reload Tags, and there are no subfolders to chase.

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
them via tagging. Set them in rekordbox — they survive selecta re-runs and
Reload Tags untouched.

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
