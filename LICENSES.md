# Third-party dependencies & licenses

selecta is **AGPL-3.0-or-later**. This file records every dependency, its
license, and how it is consumed. The distinction that matters for copyleft:

- **Imported** (linked into our process) → its copyleft can reach our code.
- **Subprocess** (invoked as a separate program) → aggregation, not linking.

> ✅ **Verified 2026-06** against each project's repository / package metadata.
> The subprocess tools (sockseek, keyfinder-cli) are copyleft but invoked as
> separate programs (aggregation), so their licenses do not reach our code.

## Imported Python libraries

| Package | License | How used |
|---|---|---|
| **essentia-tensorflow** | **AGPL-3.0** | Imported — audio analysis + MTG models. **This is why the repo is AGPL-3.0.** Bundled in Docker / `[analysis]` extra. |
| mutagen | GPL-2.0-or-later | Imported — tag read/write. |
| typer | MIT | Imported — CLI framework. |
| pydantic | MIT | Imported — config models. |
| pydantic-settings | MIT | Imported — secrets/env loading. |
| PyYAML | MIT | Imported — YAML config. |
| numpy | BSD-3-Clause | Imported — analysis math + synthetic test clips. |
| rich | MIT | Imported — CLI tables/output. |
| spotipy | MIT | Imported — optional Spotify playlist reading (`[spotify]`). |
| soundfile | BSD-3-Clause | Dev/test only — synthetic clip generation. |

mutagen is GPL but is itself MIT-incompatible only by linking; it is GPL-2.0+ and
compatible with our AGPL-3.0 (GPLv2-or-later → GPLv3 family). Confirm at release.

## Subprocess tools (aggregation — copyleft does NOT reach our code)

| Tool | License | How provided |
|---|---|---|
| **sockseek** (`fiso64/sockseek`, formerly sldl / slsk-batchdl) | **AGPL-3.0** | Auto-downloaded pinned release (v3.0.5) into the data dir at init/doctor/first sync (including inside the Docker container). Invoked, never imported — its AGPL does not reach our code. |
| **keyfinder-cli** (`evanpurkhiser/keyfinder-cli`) | GPL-3.0 | Built from source (Docker image / `scripts/install-keyfinder.sh`); invoked as a subprocess. |
| **libKeyFinder** (`mixxxdj/libkeyfinder`) | GPL-3.0 | Backing library for keyfinder-cli. |
| **ffmpeg** | LGPL-2.1+ / GPL (build-dependent) | apt/brew or Docker; invoked for decode + WAV→FLAC. |

## Runtime-fetched assets

| Asset | License | Notes |
|---|---|---|
| Essentia MTG pretrained models | **CC BY-NC-SA 4.0** | discogs-effnet + msd-musicnn embeddings, genre_discogs400 / danceability / mood_* / emomusic (arousal) heads. Fetched on first analyze, checksum-verified, cached. **Not committed.** **Non-commercial** — fine for personal DJ use; confirm before any commercial deployment. |

## Bundled vs fetched

- **Bundled in the Docker image:** ffmpeg, keyfinder-cli (compiled from source
  in a builder stage), the Python deps, and (at build) `essentia-tensorflow`.
- **Fetched at runtime:** the sockseek binary and the Essentia model files.
- **Never committed:** secrets (`.env`), the model cache, downloaded binaries,
  the SQLite db (all gitignored).
