# Third-party dependencies & licenses

selecta is **AGPL-3.0-or-later**. This file records every dependency, its
license, and how it is consumed. The distinction that matters for copyleft:

- **Imported** (linked into our process) → its copyleft can reach our code.
- **Subprocess** (invoked as a separate program) → aggregation, not linking.

> ✅ **Verified 2026-06** against each project's repository / package metadata.
> The subprocess tools (sockseek, ffmpeg) are copyleft but invoked as
> separate programs (aggregation), so their licenses do not reach our code.

## Imported Python libraries

| Package | License | How used |
|---|---|---|
| mutagen | GPL-2.0-or-later | Imported — tag read/write. |
| typer | MIT | Imported — CLI framework. |
| pydantic | MIT | Imported — config models. |
| pydantic-settings | MIT | Imported — secrets/env loading. |
| PyYAML | MIT | Imported — YAML config. |
| numpy | BSD-3-Clause | Dev/test only — synthetic test clips. |
| rich | MIT | Imported — CLI tables/output. |
| spotipy | MIT | Imported — optional Spotify playlist reading (`[spotify]`). |
| soundfile | BSD-3-Clause | Dev/test only — synthetic clip generation. |

mutagen is imported, so its license reaches our code — that's fine: it is
GPL-2.0-**or-later**, and GPLv3 explicitly permits combining with AGPL-3.0.

## Subprocess tools (aggregation — copyleft does NOT reach our code)

| Tool | License | How provided |
|---|---|---|
| **sockseek** (`fiso64/sockseek`, formerly sldl / slsk-batchdl) | **AGPL-3.0** | Auto-downloaded pinned release (v3.0.5) into the data dir at init/doctor/first sync (including inside the Docker container). Invoked, never imported — its AGPL does not reach our code. |
| **ffmpeg** | LGPL-2.1+ / GPL (build-dependent) | apt/brew or Docker; invoked for WAV/AIFF→FLAC. |
| **uv** (`astral-sh/uv`) | MIT OR Apache-2.0 | Fetched at runtime by the double-click launchers (pinned release, Astral's official installer) when the user has none, then invoked to install selecta. Never bundled in the release zips, never imported. |

## Bundled vs fetched

- **Bundled in the Docker image:** ffmpeg and the Python deps.
- **Fetched at runtime:** the sockseek binary; uv (by the release launchers).
- **In the release zips:** the selecta wheel, a constraints file, the launcher
  scripts and `LICENSE`. The wheel carries the full source (AGPL source
  availability); dependencies are downloaded by uv on first start.
- **Never committed:** secrets (`.env`), downloaded binaries, the SQLite db
  (all gitignored).
