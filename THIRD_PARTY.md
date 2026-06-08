# Third-party dependencies & licenses

selecta is **AGPL-3.0-or-later**. This file records every dependency, its
license, and how it is consumed. The distinction that matters for copyleft:

- **Imported** (linked into our process) → its copyleft can reach our code.
- **Subprocess** (invoked as a separate program) → aggregation, not linking.

> ⚠️ **Verify before release:** entries marked *(verify)* were recorded from
> memory/offline and must be confirmed against each project's repository. The
> sldl and keyfinder-cli licenses in particular drive our copyleft posture.

## Imported Python libraries

| Package | License | How used |
|---|---|---|
| **essentia-tensorflow** | **AGPL-3.0** | Imported — audio analysis + MTG models. **This is why the repo is AGPL-3.0.** Bundled in Docker / `[analysis]` extra. |
| mutagen | GPL-2.0-or-later *(verify)* | Imported — tag read/write. |
| typer | MIT | Imported — CLI framework. |
| pydantic | MIT | Imported — config models. |
| pydantic-settings | MIT | Imported — secrets/env loading. |
| PyYAML | MIT | Imported — YAML config. |
| numpy | BSD-3-Clause | Imported — analysis math + synthetic test clips. |
| rich | MIT | Imported — CLI tables/output. |
| spotipy | MIT *(verify)* | Imported — optional Spotify playlist reading (`[spotify]`). |
| soundfile | BSD-3-Clause | Dev/test only — synthetic clip generation. |

mutagen is GPL but is itself MIT-incompatible only by linking; it is GPL-2.0+ and
compatible with our AGPL-3.0 (GPLv2-or-later → GPLv3 family). Confirm at release.

## Subprocess tools (aggregation — copyleft does NOT reach our code)

| Tool | License | How provided |
|---|---|---|
| **sldl** (slsk-batchdl / sockseek) | GPL-3.0 *(verify from upstream repo)* | Auto-downloaded pinned release into the data dir; bundled in Docker. Invoked, never imported. |
| **keyfinder-cli** | GPL-3.0 *(verify)* | apt/brew or Docker; invoked as a subprocess. |
| **libKeyFinder** | GPL-3.0 *(verify)* | Backing library for keyfinder-cli. |
| **ffmpeg** | LGPL-2.1+ / GPL (build-dependent) | apt/brew or Docker; invoked for decode + WAV→FLAC. |

## Runtime-fetched assets

| Asset | License | Notes |
|---|---|---|
| Essentia MTG pretrained models | CC BY-NC-SA / model-zoo terms *(verify per model)* | Fetched on first analyze, checksum-verified, cached. **Not committed.** Non-commercial terms may apply — confirm before any commercial use. |

## Bundled vs fetched

- **Bundled in the Docker image:** ffmpeg, keyfinder-cli, the Python deps, and
  (at build) `essentia-tensorflow`.
- **Fetched at runtime:** the sldl binary and the Essentia model files.
- **Never committed:** secrets (`.env`), the model cache, downloaded binaries,
  the SQLite db (all gitignored).
