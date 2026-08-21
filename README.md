# selecta

> Turn Spotify playlists into a clean, analyzed, **rekordbox-ready** music
> library — automatically.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
![Platform: Linux | macOS](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)

`selecta` is a command-line tool that automates a DJ's collection pipeline. You
point it at Spotify playlists (or your Liked Songs, a plain `.txt` list, or a
folder of your own files); it downloads what's missing from Soulseek,
deduplicates and organizes everything, analyzes BPM / key / energy / genre /
mood locally, and writes those values into the file tags rekordbox reads. The
only manual step is the final rekordbox import.

It runs unattended on a timer, keeps its state in a local SQLite database, and is
**idempotent** — re-running never repeats work that's already done.

New here? `selecta guide` walks you through everything.

## Features

- 🎵 **Watch feeds** — Spotify playlists, `spotify:liked` / `spotify:top`
  (one-time `spotify-auth`), or local `.txt` lists; all re-polled every run so
  new adds flow in automatically. One-offs via `selecta enqueue "Artist - Title"`.
- 📥 **Bring your own files** — `selecta import` (or a watched inbox folder)
  moves Bandcamp buys and rips into the same dedup/analyze/tag pipeline;
  `selecta scan` adopts anything already sitting in the library.
- ⬇️ **Soulseek downloads** via the external `sockseek` tool (formerly `sldl`),
  auto-installed at `init` / `doctor` / first sync — including inside Docker.
- 🧹 **Smart library** — content-hash dedup, prefer-lossless, optional WAV → FLAC.
- 🔬 **Local analysis** — BPM, musical key → **Camelot**, energy, genre, and mood
  (Essentia + `keyfinder-cli`, behind pluggable backends). No Spotify audio features.
- 🏷️ **rekordbox-ready tags** — format-aware writing (MP3/FLAC/M4A) into the exact
  fields rekordbox exposes as sortable columns; playlist names ride in Grouping.
- ♻️ **Idempotent & resumable** — content-hash keyed; safe to re-run any time.
- 📒 **History & housekeeping** — `selecta history` shows what changed and when;
  opt-in `selecta prune` deletes local files for tracks you removed on Spotify.
- ⏱️ **Unattended** — ships systemd/launchd units and a Docker image.

## How it works

```
Spotify playlists            selecta enqueue "Artist - Title"
        │                             │
        ▼                             ▼
   [ sync ] ◄──── watchlist      [ queue ]  (pre-search dedup)
        │                             │
        └────────────┬────────────────┘
                     ▼
      sockseek downloads from Soulseek
                     │
                     ▼
  [ library ]  ── ingest, content-hash, dedup (prefer lossless), wav→flac
                     │
                     ▼
  [ analyze ]  ── Essentia (BPM, genre, mood, danceability, energy)
                     │     + keyfinder-cli (key → Camelot, Essentia fallback)
                     ▼
   [ tag ]   ── mutagen writes BPM / key / energy / genre / mood into files
                     │
                     ▼
  tagged library on disk  ──►  (manual)  rekordbox import + "reload tags"
```

Configuration is layered: built-in defaults → `settings.yaml` / `watchlist.yaml`
→ `.env` secrets → raw `sockseek` passthrough (`sync.extra_args`).
**Linux-first, macOS supported.**

## Before you start

You need, in order of importance:

1. **A Soulseek account** — any username/password (make a dedicated one at
   [slsknet.org](https://www.slsknet.org/); it's registered on first login).
2. **A Spotify developer app** (free, 5 min) — [dashboard](https://developer.spotify.com/dashboard)
   → Create app → tick **Web API** → add Redirect URI **exactly**
   `http://127.0.0.1:48721/callback` → copy the Client ID/secret. Under
   **User Management**, add the Spotify account you'll log in with. Note:
   Spotify requires the app owner to have **Premium**, and since 2025 playlist
   reads need a one-time browser login — the first sync opens it, prints a
   refresh token, and `SPOTIFY_REFRESH_TOKEN=` in `.env` makes it permanent.
3. **Docker** (for the one-command path), or natively: **Python 3.11+** and
   **ffmpeg** (`brew install ffmpeg` / `apt install ffmpeg`).

Everything else (the sockseek downloader, Essentia models, keyfinder-cli) is
fetched or offered automatically — `selecta init` ends with an environment
check that lists anything missing and the exact fix, and `selecta doctor`
re-checks anytime.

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

`./config` and `./data` are mounted; the database, sockseek binary, model cache,
and the library all persist under `./data`.

### Native (uv / pip)

```bash
uv venv && source .venv/bin/activate
uv pip install -e '.[analysis,spotify]'   # omit extras for a lighter install
sudo apt install ffmpeg                    # macOS: brew install ffmpeg

selecta init        # interactive setup → settings.yaml, watchlist.yaml, .env
selecta doctor      # verify the environment (also fetches sockseek)
selecta add "https://open.spotify.com/playlist/..."
selecta run         # sync → dedup → analyze → tag
```

`keyfinder-cli` (key detection) has no apt or brew package — run
[`scripts/install-keyfinder.sh`](scripts/install-keyfinder.sh) to build it (the
`init` wizard offers this), or do nothing: key detection falls back to Essentia.

### Prerequisites

| Dependency | Role | How it's provided |
|---|---|---|
| `sockseek` (formerly `sldl`) | Soulseek downloader | **Auto-downloaded** (pinned v3.0.5) into `<data>/bin/` at `init`/`doctor`/first sync — it is *not* baked into the Docker image |
| `ffmpeg` | decode + WAV→FLAC | apt/brew; bundled in Docker; checked by `doctor` |
| Essentia (`[analysis]` extra) | BPM, genre, mood, danceability, energy | `pip install 'selecta[analysis]'`; bundled in Docker |
| `keyfinder-cli` | key → Camelot (optional) | `scripts/install-keyfinder.sh`; compiled into the Docker image; falls back to Essentia |
| Essentia models | genre / mood / danceability | **Auto-fetched** on first analyze, checksum-verified, cached |
| Soulseek account | downloads | Your credentials in `.env` (a dedicated account is recommended) |
| Spotify app (optional) | playlist reading only | Create an app, put ID/secret in `.env` |
| rekordbox | final library (manual) | You install it on macOS/Windows |

## CLI reference

| Command | What it does |
|---|---|
| `guide` | A hands-on walkthrough of the whole workflow. |
| `init` | Interactive wizard; writes `settings.yaml`, `watchlist.yaml`, `.env`; fetches sockseek. |
| `doctor` | Probes deps (ffmpeg, sockseek, keyfinder-cli, Essentia, write access) and fetches sockseek if missing; non-zero exit if a required item is absent. |
| `add <source>` | Watch a source: Spotify playlist URL, `spotify:liked`, `spotify:top`, or a local `.txt` list (one `Artist - Title` per line). `--name` labels it. |
| `enqueue <url\|query>` | Queue one track (Spotify link or `artist - title`); downloads on the next run. |
| `import <paths…>` | Move your own audio files into the library (`--playlist` attaches them to a named collection); dedups, analyzes, and tags them. |
| `scan` | Adopt audio already sitting in the library that selecta doesn't know about, re-lay every file out under the current `name_format` (flattening stale subfolders), then dedup/analyze/tag. |
| `spotify-auth` | One-time browser login; saves a refresh token with the scopes Liked Songs / Top Tracks need. |
| `sync` | Download missing tracks via sockseek; upsert tracks + playlist membership. `--source` narrows it to one watched entry, to prioritise a playlist you just added. |
| `ingest` | Organize already-downloaded tracks into the library (WAV/AIFF→FLAC, rename, prune empty folders) without syncing — how you resume after stopping a run mid-download. |
| `dedup` | Collapse duplicates (content hash + ISRC + normalized artist/title; prefer lossless). |
| `analyze` | Compute BPM/key/Camelot/energy/genre/mood for new tracks; cache in SQLite. |
| `tag` | Write analysis into file tags (the fields rekordbox reads). |
| `status` | Counts by status, last sync, backlog, queue. |
| `serve` | Browser UI on `127.0.0.1:8765` — status, a button per pipeline step, live log, watchlist/queue editing. Prints a URL carrying a token that mutating endpoints require. `--open` launches a browser. |
| `history` | What changed: adds, removals, better-copy replacements, playlist changes (`--since 7d`). |
| `unwatch <source\|name>` | Stop watching a source (e.g. a playlist you deleted on Spotify) and mark its tracks removed-from-playlist; follow with `prune` to delete the files. |
| `prune` | Opt-in: delete local files for tracks removed from their Spotify feeds (asks first; `--yes` skips; never touches manual imports or tracks still in another playlist). |
| `run` | Chain `sync → poll → drain → inbox import → scan → dedup → analyze → tag` (what the scheduler calls). |

Stopped a `run` mid-download? `ingest → dedup → analyze → tag` picks up from there without re-syncing.

Global flags: `--config <dir>`, `--data <dir>`, `--verbose`, `--log-file`.

## Duplicates & playlists

A track that appears in five playlists is **one file** with five membership
rows. Dedup happens three times: before searching (the queue checks existing
tracks), at ingest (content hash — byte-identical files collapse), and across
encodings (same artist+title keeps the best copy: lossless > bitrate > size).
Playlist membership is recorded in SQLite and written into each file's
**Grouping** tag, so rekordbox can group by source playlist.

Deletes are one-way and local: removing a track from a Spotify playlist never
deletes your file, and deleting a file from the library makes selecta *forget*
it on the next run (the DB row is removed; nothing is re-downloaded — use
`enqueue` if you want it back). Spotify is read-only and is never modified.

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
Full steps and the field mapping are in [`docs/analysis.md`](docs/analysis.md).

## Documentation

| Guide | Contents |
|---|---|
| [docs/configuration.md](docs/configuration.md) | Every setting, the config layering, and secrets |
| [docs/analysis.md](docs/analysis.md) | Backends, the energy formula, vocabulary, and the rekordbox tag mapping + import workflow |
| [docs/spotify.md](docs/spotify.md) | What Spotify is used for and dev-app setup |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common problems and their fixes |

Deferred ideas and removed features live in [`FUTURE.md`](FUTURE.md).

## Development

```bash
ruff check .        # lint        (just lint)
mypy src            # type-check  (just typecheck)
pytest -m "not native"   # fast suite (just test)
pytest                   # full suite incl. heavy native deps (just test-all)
```

Tests never touch the network or use real audio — synthetic clips are generated
at runtime. See [`CLAUDE.md`](CLAUDE.md) for the working rules and
[`FUTURE.md`](FUTURE.md) for the roadmap.

## Legal & licensing

selecta is licensed under **AGPL-3.0-or-later** (see [`LICENSE`](LICENSE)) because
Essentia is imported as a library and its copyleft reaches this code. Tools that
are merely *invoked as subprocesses* (`sockseek`, `keyfinder-cli`) are
aggregation, not linking. Every dependency and its license is recorded in
[`LICENSES.md`](LICENSES.md). The Essentia models are CC BY-NC-SA 4.0
(non-commercial) — fine for personal use; check before any commercial deployment.

**On downloading:** the legality of downloading any particular track is **your
responsibility**. selecta is a general-purpose downloader/organiser; it does not
circumvent DRM (Spotify is read only for track *listings*) and never shares your
files. Use a dedicated Soulseek account and be considerate of the network.
