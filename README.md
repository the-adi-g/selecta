# selecta

A command-line tool that automates a DJ's music-collection pipeline — from a
Spotify playlist (or a loose `artist - title` query) all the way to **correctly
tagged files ready for rekordbox**, with minimal manual steps.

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

Everything above the manual step runs unattended on a timer. State lives in a
local SQLite database; configuration is layered (defaults → YAML → secrets →
passthrough). **Linux-first**, macOS supported.

> **Status:** v0.1 in development. See [`PRD.md`](PRD.md) for the full spec and
> the phased build plan, and [`CLAUDE.md`](CLAUDE.md) for the working rules.

---

## Assumptions

(Per PRD §3 — recorded here; if any proves false, the stated default applies.)

1. **Python 3.11+** runtime.
2. You supply your own **Soulseek account** (a dedicated one is recommended) and
   optionally **Spotify API credentials** for playlist reading. These go in
   `.env`, never committed.
3. **rekordbox runs on a separate machine** (macOS/Windows). selecta only
   produces tagged files; moving them to that machine is your choice
   (shared folder, Syncthing, external SSD).
4. **ffmpeg** is available (bundled in Docker; checked by `doctor` natively).
5. The legality of downloading any given track is **your responsibility**. This
   is a general-purpose downloader/organiser — be a good Soulseek citizen.

---

## Prerequisites

| Dependency | Role | How it's provided |
|---|---|---|
| `sldl` (slsk-batchdl / "sockseek") | Soulseek downloader | **Auto-downloaded** into the data dir's `bin/`, pinned release; bundled in Docker |
| `ffmpeg` | decode + WAV→FLAC | Docker bundles it; native via apt/brew; `doctor` checks |
| `keyfinder-cli` (+ libKeyFinder) | key detection | Docker bundles it; native: `brew install keyfinder-cli` (macOS) or build from [source](https://github.com/evanpurkhiser/keyfinder-cli) (not in apt); optional (falls back to Essentia) |
| Essentia models | genre / mood / danceability | **Auto-fetched** on first analyze, checksum-verified, cached |
| Spotify app (optional) | playlist reading | Create an app, put ID/secret in `.env` |
| Soulseek account | downloads | Your creds in `.env` |
| rekordbox | final library (manual) | You install it on macOS/Windows |

---

## Install & run

### Docker (the "clone and run" path)

> The image is **large** — `essentia-tensorflow` pulls in TensorFlow.

```bash
git clone <this repo> && cd music-downloader/docker
cp .env.example .env            # fill in SLSK_USER / SLSK_PASS (+ Spotify, optional)
mkdir -p config data
#   put a watchlist.yaml in ./config (or run `selecta init` in the container)
docker compose run --rm selecta run
```

`./config` and `./data` are mounted; the db, sldl binary, model cache, and the
library all persist under `./data`.

### Native (uv / pip)

```bash
uv venv && source .venv/bin/activate
uv pip install -e '.[analysis,spotify]'   # omit extras for a lighter dev install
sudo apt install ffmpeg                     # macOS: brew install ffmpeg
# keyfinder-cli is optional (key detection): brew install keyfinder-cli on macOS,
# or build from https://github.com/evanpurkhiser/keyfinder-cli — it's not in apt.
# Without it, set analysis.key_backend: essentia.
selecta init        # interactive setup → settings.yaml, watchlist.yaml, .env
selecta doctor      # verify the environment (must be green)
selecta add "https://open.spotify.com/playlist/..."
selecta run         # sync → dedup → analyze → tag
```

---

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

See [`docs/configuration.md`](docs/configuration.md) for every setting, and
[`docs/analysis.md`](docs/analysis.md) for the energy formula and genre/mood
vocabulary.

## On-the-go ingestion (v0.2)

Keep the crate filling automatically via two outbound-only channels into one
shared queue: **watched Spotify playlists** (polled on every run) and a
**Telegram bot** (`selecta listen`) you can forward links to. An **optional LLM
agent** resolves messy requests — and it's provider-neutral (OpenAI, OpenRouter,
Groq, or a local Ollama/LM Studio), so you can use any LLM. Full guide:
[`docs/ingestion.md`](docs/ingestion.md).

---

## rekordbox: one-time setup + manual import

selecta's job ends at tagged files. To get rekordbox to **trust** those tags
(rather than re-analysing): in *Preferences*, enable importing key from file
tags and disable rekordbox's own key analysis, import the folder, then
**"reload tags"**. Full steps in [`docs/rekordbox.md`](docs/rekordbox.md).

---

## Scheduling

Run unattended via the units in [`deploy/`](deploy/):

- **systemd** (Linux): install `selecta.service` + `selecta.timer` as user units.
- **launchd** (macOS): install `com.selecta.run.plist` as a LaunchAgent.

Or set `schedule.mode: timer` and use the Docker path on a host timer. Because
every command is **idempotent**, a re-run that finds nothing new does nothing.

---

## Troubleshooting

- **`doctor` says ffmpeg missing** → `sudo apt install ffmpeg` (or `brew install ffmpeg`).
- **No key on tracks** → install `keyfinder-cli`, or set `analysis.key_backend: essentia`.
- **`analyze` errors about Essentia** → `pip install 'selecta[analysis]'` (heavy).
- **Spotify 403 on audio features** → expected; selecta never calls audio-features
  (deprecated Nov 2024). It reads playlist *listings* only.
- **WAV files have no tags** → they're transcoded to FLAC on ingest (default on).

---

## Legal & licensing

selecta is licensed under **AGPL-3.0-or-later** (see [`LICENSE`](LICENSE)) because
Essentia is imported as a library and its copyleft reaches this code. Tools that
are merely *invoked as subprocesses* (`sldl`, `keyfinder-cli`) are aggregation,
not linking. Every dependency and its license is recorded in
[`THIRD_PARTY.md`](THIRD_PARTY.md).

**On downloading:** the legality of downloading any particular track is your
responsibility. selecta is a general-purpose downloader/organiser; it does not
circumvent DRM (Spotify is read only for track *listings*) and never shares your
files. Use a dedicated Soulseek account and be considerate of the network.

### License header convention

The repository-level `LICENSE` governs all files. Non-trivial modules carry a
single SPDX line — `# SPDX-License-Identifier: AGPL-3.0-or-later` — rather than a
full header block.
