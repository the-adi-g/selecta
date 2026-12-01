# selecta

> Build a tidy, deduplicated local music library from your Spotify playlists.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
![Platform: Linux | macOS | Windows](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey.svg)

`selecta` is a command-line tool that uses your Spotify playlists as the
tracklist for a folder of local files — the kind DJs and offline listeners
need. Every `run` reads each playlist from the Spotify API, works out which
tracks your library is missing, looks for exactly those on the Soulseek
network (via the external `sockseek` tool), writes clean metadata into each
file's tags, and files it by name.

It keeps its state in a local SQLite database and is **idempotent** — a run
with nothing new to fetch does nothing at all.

> ⚖️ **Use it responsibly.** selecta organises music; it grants no rights to
> any. A streaming subscription does not license downloads. Only fetch
> recordings you're entitled to — ones you've bought, that are freely
> licensed, or that the rights-holder shares. See [Legal](#legal--licensing).

New here? `selecta guide` walks you through it.

## Not a coder? Start here

No terminal, Python or git needed, on macOS or Windows. You need **Spotify
Premium** (Spotify only lets Premium accounts make the free developer app
selecta reads playlists with) and about 15 minutes once.

1. Download **`selecta-mac.zip`** or **`selecta-windows.zip`** from the
   [latest release](https://github.com/the-adi-g/selecta/releases/latest) and
   unzip it (Windows: right-click → **Extract All**).
2. Double-click **`Start selecta.command`** (Mac) or **`Start selecta.bat`**
   (Windows). The first time, your computer warns about a file from the
   internet. Mac: click **Done**, then **System Settings → Privacy & Security
   → Open Anyway**. Windows: **More info → Run anyway** (and **Run** if an
   "Open File" box asks too).
3. The first start sets everything up (a few minutes), then your browser opens
   the setup screens. Follow them; keep the small window open while you use it.

Next time, double-click the same file: it skips the setup and opens the
dashboard. To update, close the old window, then unzip the new release and
double-click its Start file. `READ ME FIRST.txt` in the zip has the details,
including how to uninstall.

## Features

- 🎵 **Watch playlists** — `selecta add <playlist url>`; every run re-reads them,
  so new additions flow in. One-offs: `selecta enqueue <track url | "artist - title">`.
- 🧠 **Deduplicated before it downloads** — every listed track is matched against
  what you have by Spotify id, then ISRC, then artist + title. A song in five
  playlists is one file, downloaded once.
- ⬇️ **One sockseek run per sync** — a CSV of exactly the missing tracks
  (artist, title, album, length), never a playlist URL to second-guess.
- 🎚️ **FLAC or 320 kbps MP3, nothing less** — every delivered MP3 is measured;
  anything under 320 kbps is rejected and searched again next run.
- 🏷️ **Spotify metadata in the file** — artist, title, album, ISRC and the
  Spotify track id replace whatever the Soulseek peer tagged.
- 🛠️ **Maintained** — delete one of its files and it's downloaded again while a
  playlist still lists it. `selecta prune` deletes tracks every playlist dropped.
- 🙈 **Minds its own business** — only files selecta downloaded are ever touched.
  Anything else in the library folder is ignored.
- 📒 **History** — `selecta history` shows what arrived, left, or was replaced.
- ⏱️ **Unattended** — browser UI (`selecta serve`), systemd/launchd units, Docker image.

## How it works

```
watched Spotify playlists ──► [ poll ]  Spotify API: id, ISRC, artists, title, album, length
                                 │
                                 ▼
                          [ match ]  spotify id → ISRC → artist+title against the ledger
                                 │   (only recordings never seen become "wanted")
                                 ▼
                         [ download ]  one sockseek run: CSV of the wanted tracks
                                 │     FLAC or MP3 ≥ 320 kbps, length within 3 s
                                 ▼
                          [ ingest ]  write Spotify tags, file as "{artist} - {title}"
                                 │
                                 ▼
                           [ dedup ]  same ISRC / artist+title → keep the best copy
```

Configuration is layered: built-in defaults → `settings.yaml` / `watchlist.yaml`
→ `.env` secrets → raw `sockseek` passthrough (`sync.extra_args`).
**Linux, macOS and Windows.**

## Before you start

1. **A Soulseek account** — any username/password (make a dedicated one at
   [slsknet.org](https://www.slsknet.org/); it's registered on first login).
2. **A Spotify developer app** (free, 5 min) — [dashboard](https://developer.spotify.com/dashboard)
   → Create app → tick **Web API** → add Redirect URI **exactly**
   `http://127.0.0.1:48721/callback` → copy the Client ID/secret. Under
   **User Management**, add the Spotify account you'll log in with. Spotify
   requires the app owner to have **Premium**, and playlist reads need a
   one-time browser login: `selecta spotify-auth`.
3. **Python 3.11+**, or **Docker** for the one-command path.

The sockseek downloader is fetched automatically (pinned v3.0.5) — `selecta init`
ends with an environment check, and `selecta doctor` re-checks anytime.

## Quick start

```bash
uv venv && source .venv/bin/activate
uv pip install -e .

selecta init           # library path + credentials → settings.yaml, watchlist.yaml, .env
selecta spotify-auth   # one-time Spotify login
selecta add "https://open.spotify.com/playlist/..."
selecta run            # poll → download what's missing → tag → dedup
```

Docker: `./setup.sh` does the same inside a container (the image is
`linux/amd64`; sockseek has no linux-arm64 build). The library lands at
`docker/data/library`.

### Prerequisites

| Dependency | Role | How it's provided |
|---|---|---|
| `sockseek` (formerly `sldl`) | Soulseek downloader | **Auto-downloaded** (pinned v3.0.5) into `<data>/bin/` at `init`/`doctor`/first sync |
| Spotify app + login | reading playlists | Client ID/secret in `.env`; `selecta spotify-auth` mints the refresh token |
| Soulseek account | downloads | `SLSK_USER` / `SLSK_PASS` in `.env` (a dedicated account is recommended) |

## CLI reference

| Command | What it does |
|---|---|
| `guide` | A hands-on walkthrough. |
| `init` | Interactive setup; writes `settings.yaml`, `watchlist.yaml`, `.env`; fetches sockseek. |
| `doctor` | Checks Python, sockseek, writable dirs, Soulseek + Spotify credentials. |
| `spotify-auth` | One-time browser login; saves the refresh token playlist reads need. |
| `add <playlist>` | Watch a Spotify playlist. `--name` labels it. |
| `unwatch <playlist\|name>` | Stop watching; its tracks are marked removed (files stay — see `prune`). |
| `enqueue <track url\|"artist - title">` | Want one track, resolved through Spotify; downloads on the next run. |
| `sync` | Poll the playlists, download what's missing, tag and file it. `--source` does one playlist. |
| `ingest` | Tag and file already-downloaded tracks without polling — resume a stopped run. |
| `dedup` | Collapse duplicate recordings among selecta's files (lossless > bitrate > size). |
| `run` | `sync` then `dedup` — what the scheduler calls. |
| `status` | Counts by state, what Soulseek couldn't find yet, tracks playlists dropped. |
| `history` | What changed: arrivals, replacements, re-downloads, playlist changes (`--since 7d`). |
| `prune` | Delete files for tracks every playlist dropped (asks first; never touches `enqueue`d tracks). |
| `serve` | Browser UI on `127.0.0.1:8765` — status, a button per step, live log, watchlist/queue editing. |
| `app` | What the double-click launcher runs: opens the browser UI (guided setup on first launch), fetches new music on open and every `schedule.interval_minutes` while open. A second launch reopens the running copy. |

Global flags: `--config <dir>`, `--data <dir>`, `--verbose`, `--log-file`.

## What selecta owns

The database is a ledger of Spotify tracks and the files selecta downloaded for
them. Each track is `wanted` (listed, no file yet) → `downloaded` (sockseek
delivered it into `<library>/.incoming`) → `ready` (tagged and filed).

- **Files you put in the library yourself are never touched** — not moved,
  not deduplicated against, not deleted. If one happens to hold a name selecta
  wants, selecta's file gets a ` (2)` suffix instead.
- **A track removed from a playlist** keeps its file; `status` lists it, and
  `prune` deletes it once no playlist lists it.
- **A file you delete** is downloaded again on the next run while a playlist
  still lists it.
- Spotify is read-only and is never modified.

## Scheduling

Run unattended via the units in [`deploy/`](deploy/): **systemd**
(`selecta.service` + `selecta.timer`) on Linux, or **launchd**
(`com.selecta.run.plist`) on macOS. Because every command is idempotent, a
scheduled run that finds nothing new does nothing.

## Documentation

| Guide | Contents |
|---|---|
| [docs/configuration.md](docs/configuration.md) | Every setting, the config layering, and secrets |
| [docs/spotify.md](docs/spotify.md) | What Spotify is used for and dev-app setup |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common problems and their fixes |

Deferred ideas and removed features live in [`FUTURE.md`](FUTURE.md).

## Development

```bash
ruff check .        # lint        (just lint)
mypy src            # type-check  (just typecheck)
pytest              # tests       (just test)
```

Tests never touch the network or use real audio — Spotify and sockseek are
faked, and synthetic clips are generated at runtime. See [`CLAUDE.md`](CLAUDE.md)
for the working rules.

Release zips for the double-click path: `python scripts/build_release.py`
(needs `uv`) writes `dist/selecta-mac.zip` and `dist/selecta-windows.zip`. The
launchers are rendered from `packaging/`.

## Legal & licensing

selecta is licensed under **AGPL-3.0-or-later** (see [`LICENSE`](LICENSE)).
`sockseek` (AGPL-3.0) is only ever *invoked as a subprocess* — aggregation,
not linking. Every dependency and its license is recorded in
[`LICENSES.md`](LICENSES.md).

**On downloading:** selecta is a library-management tool. It doesn't host,
stream, or share music, and it grants you no rights to any. Whether you may
download a particular recording depends on the recording and on where you live
— **that is your responsibility**. Paying for a streaming service does not, on
its own, entitle you to download copies. Good-faith uses include rebuilding a
library of music you've bought, and fetching freely licensed or
artist-shared releases.

- **No DRM is circumvented.** Spotify is read only for track *listings* and
  metadata; no audio ever comes from Spotify.
- **Nothing is uploaded.** sockseek only downloads; selecta never shares your
  files. Your IP address is still visible to the peers you download from.
- **Spotify's terms are yours to keep.** You read Spotify through your own
  developer app, under the [Spotify Developer Terms](https://developer.spotify.com/terms)
  and [Developer Policy](https://developer.spotify.com/policy); Spotify can
  revoke an app it considers non-compliant.
- **Be a good Soulseek citizen.** Use a dedicated account and be considerate
  of the network.

selecta is provided **as is, without warranty** (AGPL-3.0 §15–16).
