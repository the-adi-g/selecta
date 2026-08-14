# selecta

> Turn Spotify playlists (or loose `artist - title` queries) into a clean,
> analyzed, **rekordbox-ready** music library — automatically.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
![Platform: Linux | macOS](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)

`selecta` is a command-line tool that automates a DJ's collection pipeline. You
point it at playlists or track names; it downloads them from Soulseek,
deduplicates and organizes them, analyzes BPM / key / energy / genre / mood
locally, and writes those values into the file tags rekordbox reads. The only
manual step is the final rekordbox import.

It runs unattended on a timer, keeps its state in a local SQLite database, and is
**idempotent** — re-running never repeats work that's already done.

## Features

- 🎵 **Source from Spotify or plain text** — a playlist URL or an `artist - title` query.
- ⬇️ **Soulseek downloads** via the external `sldl` tool, which is auto-installed on first use.
- 🧹 **Smart library** — content-hash dedup, prefer-lossless, optional WAV → FLAC.
- 🔬 **Local analysis** — BPM, musical key → **Camelot**, energy, genre, and mood
  (Essentia + `keyfinder-cli`, behind pluggable backends). No Spotify audio features.
- 🏷️ **rekordbox-ready tags** — format-aware writing (MP3/FLAC/M4A) into the exact
  fields rekordbox exposes as sortable columns.
- ♻️ **Idempotent & resumable** — content-hash keyed; safe to re-run any time.
- ⏱️ **Unattended** — ships systemd/launchd units and a Docker image.
- 🤖 **On-the-go ingestion (v0.2)** — watched playlists, a Telegram bot, and an
  optional provider-neutral LLM to resolve messy requests.

## How it works

```
Spotify playlists / loose queries
        │
        ▼
   [ sync ]  ── wraps external sldl ── downloads from Soulseek
        │
        ▼
  [ library ]  ── ingest, content-hash, dedup (prefer lossless), wav→flac
        │
        ▼
  [ analyze ]  ── Essentia (BPM, genre, mood, danceability, energy)
        │          + keyfinder-cli (key → Camelot)   [pluggable backends]
        ▼
   [ tag ]   ── mutagen writes BPM / key / energy / genre / mood into files
        │
        ▼
  tagged library on disk  ──►  (manual)  rekordbox import + "reload tags"
```

Configuration is layered: built-in defaults → `settings.yaml` / `watchlist.yaml`
→ `.env` secrets → raw `sldl` passthrough. **Linux-first, macOS supported.**

## Quick start

### One command (recommended)

The guided setup script does everything: checks Docker, prompts for your
credentials, writes the config, builds the image (with your approval), and does a
first run. Nothing destructive happens without a prompt.

```bash
git clone https://github.com/the-adi-g/selecta.git && cd selecta
./setup.sh
```

Works the same on **macOS and Linux** — the only prerequisite is
[Docker](https://docs.docker.com/get-docker/). Your organised library lands at
`docker/data/library`; point rekordbox there.

> **Apple Silicon note:** the image is pinned to `linux/amd64` and runs under
> Docker Desktop's emulation, because Essentia has no Linux-ARM build. Analysis is
> slower under emulation but everything works with no native toolchain.

### Docker (manual)

```bash
cd selecta/docker
cp .env.example .env            # fill in SLSK_USER / SLSK_PASS (+ Spotify, optional)
mkdir -p config data            # put a settings.yaml + watchlist.yaml in ./config
docker compose run --rm selecta run
```

`./config` and `./data` are mounted; the database, `sldl` binary, model cache,
and the library all persist under `./data`.

### Native (uv / pip)

```bash
uv venv && source .venv/bin/activate
uv pip install -e '.[analysis,spotify]'   # omit extras for a lighter install
sudo apt install ffmpeg                    # macOS: brew install ffmpeg

selecta init        # interactive setup → settings.yaml, watchlist.yaml, .env
selecta doctor      # verify the environment (should be all-green)
selecta add "https://open.spotify.com/playlist/..."
selecta run         # sync → dedup → analyze → tag
```

`keyfinder-cli` (key detection) is optional and not in apt — install it via
`brew install keyfinder-cli` (macOS) or [from source](https://github.com/evanpurkhiser/keyfinder-cli),
or set `analysis.key_backend: essentia` to use Essentia instead.

### Prerequisites

| Dependency | Role | How it's provided |
|---|---|---|
| `sldl` (a.k.a. `sockseek`) | Soulseek downloader | **Auto-downloaded** (pinned release) into `<data>/bin/`; bundled in Docker |
| `ffmpeg` | decode + WAV→FLAC | apt/brew; bundled in Docker; checked by `doctor` |
| Essentia (`[analysis]` extra) | BPM, genre, mood, danceability, energy | `pip install 'selecta[analysis]'`; bundled in Docker |
| `keyfinder-cli` | key → Camelot (optional) | brew / source; falls back to Essentia |
| Essentia models | genre / mood / danceability | **Auto-fetched** on first analyze, checksum-verified, cached |
| Soulseek account | downloads | Your credentials in `.env` (a dedicated account is recommended) |
| Spotify app (optional) | playlist reading only | Create an app, put ID/secret in `.env` |
| rekordbox | final library (manual) | You install it on macOS/Windows |

## CLI reference

| Command | What it does |
|---|---|
| `init` | Interactive wizard; writes `settings.yaml`, `watchlist.yaml`, `.env`. |
| `doctor` | Probes deps (ffmpeg, sldl, keyfinder-cli, Essentia, write access); non-zero exit if a required item is missing. |
| `add <url\|query>` | Append a Spotify URL or loose query to the watchlist (`--crate`, `--name`). |
| `sync` | Download missing tracks via sldl; upsert tracks + playlist membership. |
| `dedup` | Collapse duplicates (content hash + normalized artist/title; prefer lossless). |
| `analyze` | Compute BPM/key/Camelot/energy/genre/mood for new tracks; cache in SQLite. |
| `tag` | Write analysis into file tags (the fields rekordbox reads). |
| `status` | Counts by status, last sync, backlog, queue. |
| `run` | Chain `sync → poll → drain → dedup → analyze → tag` (what the scheduler calls). |
| `enqueue <url\|query>` | Add one track to the on-the-go queue (v0.2). |
| `listen` | Run the Telegram ingestion listener (v0.2). |

Global flags: `--config <dir>`, `--data <dir>`, `--dry-run`, `--verbose`, `--log-file`.

## Scheduling

Run unattended via the units in [`deploy/`](deploy/): **systemd**
(`selecta.service` + `selecta.timer`) on Linux, or **launchd**
(`com.selecta.run.plist`) on macOS. Or set `schedule.mode: timer` and run the
Docker path on a host timer. Because every command is idempotent, a scheduled
run that finds nothing new does nothing.

## rekordbox

selecta's job ends at tagged files — rekordbox has no headless import API. To get
rekordbox to **trust** those tags instead of re-analysing: disable its own key
analysis (or set it to read from tags), import the folder, then **Reload Tags**.
Full steps and the field mapping are in [`docs/rekordbox.md`](docs/rekordbox.md).

## Documentation

| Guide | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Module layout and data flow |
| [docs/configuration.md](docs/configuration.md) | Every setting, the config layering, and secrets |
| [docs/analysis.md](docs/analysis.md) | Backends, the energy formula, and the genre/mood vocabulary |
| [docs/rekordbox.md](docs/rekordbox.md) | Tag-field mapping + the manual import workflow |
| [docs/spotify.md](docs/spotify.md) | What Spotify is used for, dev-app setup, and playlist/reorg ideas |
| [docs/ingestion.md](docs/ingestion.md) | v0.2 on-the-go ingestion (watched playlists, Telegram, LLM) |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common problems and their fixes |

## Development

```bash
ruff check .        # lint        (just lint)
mypy src            # type-check  (just typecheck)
pytest -m "not native"   # fast suite (just test)
pytest                   # full suite incl. heavy native deps (just test-all)
```

Tests never touch the network or use real audio — synthetic clips are generated
at runtime. See [`PRD.md`](PRD.md) for the full spec and [`CLAUDE.md`](CLAUDE.md)
for the working rules.

## Legal & licensing

selecta is licensed under **AGPL-3.0-or-later** (see [`LICENSE`](LICENSE)) because
Essentia is imported as a library and its copyleft reaches this code. Tools that
are merely *invoked as subprocesses* (`sldl`, `keyfinder-cli`) are aggregation,
not linking. Every dependency and its license is recorded in
[`THIRD_PARTY.md`](THIRD_PARTY.md). The Essentia models are CC BY-NC-SA 4.0
(non-commercial) — fine for personal use; check before any commercial deployment.

**On downloading:** the legality of downloading any particular track is **your
responsibility**. selecta is a general-purpose downloader/organiser; it does not
circumvent DRM (Spotify is read only for track *listings*) and never shares your
files. Use a dedicated Soulseek account and be considerate of the network.
