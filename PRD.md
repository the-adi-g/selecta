# selecta — Product Requirements Document

> A build specification for **Claude Code**. This document is both *what to build* (product spec) and *how to build it* (a phased runbook with explicit git, testing, and documentation steps). Follow it top to bottom. Where it says "commit," make a real git commit with the given message. Do not skip the testing steps.

---

## 0. TL;DR for the builder

Build a command-line tool called **`selecta`** that automates a DJ's music-collection pipeline:

1. **Sync** — read the user's Spotify playlists / loose track queries and download missing tracks from Soulseek via the external `sldl` tool.
2. **Library** — organise downloads into a single canonical library, deduplicating (content hash + normalized title/artist + prefer-lossless).
3. **Analyze** — compute BPM, musical key (Camelot), energy, genre, and mood for each new track using **Essentia** (+ `keyfinder-cli` for key).
4. **Tag** — write those values into the audio files' metadata with `mutagen`, in the fields rekordbox reads and sorts on.
5. (Out of scope to automate) The user manually imports the tagged folder into **rekordbox**.

State lives in a local SQLite database. Configuration is layered (defaults → YAML files → secrets → passthrough) with an interactive setup wizard. The whole thing ships as a Docker image (the "clone and run" path) plus a native install path.

**The product must be runnable, tested, documented, licensed, and committed to git when you are done.**

---

## 1. Context & decisions already made

These decisions are settled. Do not re-litigate them; implement them.

| Decision | Resolution | Why |
|---|---|---|
| Analysis engine | **Essentia** (`essentia-tensorflow`) + `keyfinder-cli` for key | Best free all-in-one; pretrained MTG models give genre/mood/danceability |
| Spotify audio features | **Not used** — deprecated Nov 2024 (403 for new apps) | Spotify is used *only* to list playlist tracks; all features come from local analysis |
| rekordbox integration | **Manual import only**, no automation | rekordbox has no headless import API on any OS |
| Repo license | **AGPL-3.0** | Essentia is imported as a library (AGPLv3); copyleft reaches our code |
| Primary OS | **Linux** (Ubuntu), with macOS supported | The user runs Ubuntu; no Wine/Windows-in-Linux |
| Key detection backend | `keyfinder-cli` (GPL) invoked as a **subprocess** | Aggregation, not linking — its GPL does not infect our code |
| Distribution | Docker (default) + native `uv` path | sldl + Essentia + keyfinder are painful to install by hand |
| Project name | `selecta` | Settled name. **Must not be hardcoded** — see §5.4 so it stays swappable |

---

## 2. Goals & non-goals

### Goals
- One CLI that takes the user from "Spotify playlist" to "correctly tagged files ready for rekordbox" with minimal manual steps.
- Idempotent and incremental: re-running only does new work (fill-the-diff on playlists, skip already-analyzed/tagged files).
- Schedulable headless (cron / systemd timer / launchd) so it can run unattended.
- Portable: a stranger can `git clone` and run it via Docker without fighting native dependencies.
- Honest, complete documentation and licensing.

### Non-goals (explicitly out of scope)
- Automating the rekordbox import step (impossible without a headless API).
- Any GUI / web interface (CLI only for v0.1).
- Circumventing streaming-service DRM. Spotify is only read for *track listings*; audio comes from Soulseek.
- Beatgrid/cue-point generation (future; Essentia/MIK could add later).
- Acting as a Soulseek *server* or sharing the user's files.

---

## 3. Assumptions

Record these in the README. If any proves false at build time, note it and proceed with the stated default.

1. **Python 3.11+** is the target runtime (Essentia wheels and modern typing).
2. The user supplies their own **Soulseek account** (a *separate* account is recommended per sldl's guidance) and, optionally, **Spotify API credentials** (client ID/secret) for playlist reading. These are provided via `.env`, never committed.
3. **rekordbox is installed on a separate macOS/Windows machine** (or partition). The pipeline only produces tagged files; getting them onto that machine is the user's choice (shared folder, Syncthing, or external SSD) — document the options but do not build a sync daemon in v0.1.
4. **ffmpeg** is available (bundled in Docker; checked by `doctor` in native installs).
5. The legality of downloading any given track is the **user's responsibility**; this tool is a general-purpose downloader/organiser. State this plainly in the README.
6. Network egress is available at build/run time to fetch the `sldl` binary and Essentia model files.
7. The user is comfortable editing a YAML file after the first-run wizard.

---

## 4. Architecture

```
Spotify playlists / loose queries
        │
        ▼
   [ sync ]  ── wraps external sldl ── downloads from Soulseek
        │            (state: sldl _index.csv + our SQLite)
        ▼
  [ library ]  ── ingest, content-hash, dedup (prefer lossless), optional wav→flac
        │
        ▼
  [ analyze ]  ── Essentia (BPM, genre, mood, danceability, energy)
        │          + keyfinder-cli (key → Camelot)   [pluggable backends]
        │          results cached in SQLite, keyed by content hash
        ▼
   [ tag ]   ── mutagen writes BPM / key / energy / genre / mood into files
        │          (ID3 for mp3, Vorbis for flac, MP4 atoms for m4a)
        ▼
  tagged library on disk  ──►  (manual)  rekordbox import + "reload tags"
```

Everything above the dashed manual step runs unattended on a timer.

### 4.1 Configuration model (layered, highest precedence wins)
1. **Baked-in defaults** (opinionated, DJ-friendly).
2. **`config/settings.yaml`** — global app preferences (user-edited).
3. **`config/watchlist.yaml`** — the list of Spotify playlists / loose queries.
4. **`.env` / OS keyring** — Soulseek + Spotify credentials.
5. **`extra_args`** — raw passthrough of any `sldl` flag not surfaced by the app.

Precedence: `extra_args` > YAML files > defaults. Credentials are always separate from YAML.

An interactive `selecta init` wizard generates layers 2–4 on first run.

### 4.2 Pluggable analyzer interface
Define a small protocol so analysis backends can be swapped:

```
Analyzer (protocol)
  ├─ TempoProvider.tempo(path) -> float (BPM)
  ├─ KeyProvider.key(path) -> Key (musical key + Camelot)
  └─ TaggerProvider.high_level(path) -> {genre, mood, danceability, energy}

Default composition:
  TempoProvider   -> EssentiaTempo (RhythmExtractor2013)
  KeyProvider     -> KeyfinderCliKey (subprocess)   [fallback: EssentiaKey]
  TaggerProvider  -> EssentiaModels (MTG pretrained genre/mood/danceability)
```

Backends register by name in config (`analysis.key_backend: keyfinder | essentia`), so the user can choose. Mixed In Key is *not* implemented (proprietary, Mac/Win only) but the interface must leave room for it.

---

## 5. Tech stack & dependencies

### 5.1 Python packages (declare in `pyproject.toml`)
- `typer` — CLI framework.
- `pydantic` + `pydantic-settings` — config models & validation.
- `pyyaml` — YAML loading.
- `mutagen` — tag writing (ID3 / Vorbis / MP4).
- `essentia-tensorflow` — audio analysis + pretrained models.
- `numpy` — required by Essentia / energy scoring.
- `rich` — pretty CLI output (status tables, `doctor` report).
- `spotipy` — **optional extra** (`selecta[spotify]`) for richer playlist diffing; the default path lets `sldl` read Spotify directly.
- Dev: `pytest`, `pytest-mock`, `ruff`, `mypy`.

### 5.2 External tools that live OUTSIDE the project
Document each in the README under "Prerequisites," and have `selecta doctor` verify them.

| Dependency | Role | How it's provided |
|---|---|---|
| `sldl` (slsk-batchdl, now "sockseek") binary | Soulseek downloader | **Auto-downloaded** by `selecta` into a vendored `bin/` for the host OS/arch; pinned to a known release tag. Bundled in the Docker image. |
| `ffmpeg` | Audio decode + wav→flac transcode | Docker bundles it; native install via apt/brew; `doctor` checks. |
| `keyfinder-cli` (+ libKeyFinder) | Key detection | Docker bundles it (apt); native install via apt/brew; optional — falls back to Essentia key if absent. |
| Essentia pretrained models | Genre / mood / danceability | **Auto-fetched** on first analyze from the MTG model zoo, cached locally, checksum-verified. |
| Spotify Developer app | Playlist reading (optional path) | User creates an app, puts client ID/secret in `.env`. Reading playlists is NOT deprecated. |
| Soulseek account | Auth for downloads | User-supplied creds in `.env`. Recommend a dedicated account. |
| rekordbox | Final DJ library (manual) | Installed by the user on macOS/Windows; not touched by this tool. |
| Docker (optional) | Containerised run path | User installs Docker if using that path. |

### 5.3 The sldl rename
The downloader has been renamed `slsk-batchdl` → `sldl` → `sockseek`. Pin to a specific release and centralise the binary name/URL in one config constant so a future rename is a one-line change. Verify the pinned version's CLI flags against the wrapper at build time.

### 5.4 Project name — must NOT be hardcoded
The name `selecta` is the chosen name for v1, but it must be swappable in one edit, not via a find-and-replace across the codebase (same principle as §5.3 for the sldl binary).

- The name appears **structurally** in exactly two unavoidable places: the package directory `src/selecta/` and `pyproject.toml` (`[project] name` + the console-script entry point). Treat those as the source of truth.
- Everywhere in **code and at runtime** — the CLI's own command/help name, XDG/AppDirs config & data directory names, the SQLite/log file names and paths, log prefixes, Docker image/compose service names, and systemd/launchd unit names — must **derive from a single `APP_NAME` constant** (e.g. in `selecta/__init__.py` or `config.py`), read from package metadata where possible. Import that constant; never repeat the bare string literal `"selecta"` in modules.
- Result: renaming the project later is changing `APP_NAME` (and the `pyproject` name + package dir) — not hunting string literals through every file. Do not scatter the name through `sync.py`, `tag.py`, paths, or messages.

---

## 6. Data model (SQLite, `data/pipeline.db`)

SQLite is the single source of truth for pipeline state. The sldl `_index.csv` is treated as sldl's own scratch file, parsed but not authoritative.

| Table | Key columns | Notes |
|---|---|---|
| `tracks` | `id`, `content_hash` (UNIQUE), `filepath`, `title`, `artist`, `album`, `format`, `status`, `added_at` | `status` ∈ {downloaded, analyzed, tagged}. Hash is over **file content**, not path. |
| `analysis` | `track_id` (FK), `bpm`, `key`, `camelot`, `energy`, `genre`, `mood`, `danceability`, `analyzer_version`, `analyzed_at` | One row per track; recomputed only if `analyzer_version` changes. |
| `playlists` | `id`, `source` (spotify url / query), `name`, `last_synced` | The watchlist, persisted. |
| `playlist_tracks` | `playlist_id` (FK), `track_id` (FK) | Many-to-many membership → lets rekordbox crates be reconstructed. |
| `sync_runs` | `id`, `started_at`, `finished_at`, `added`, `failed` | Run log for the scheduler. |

Provide a tiny migration mechanism (a `schema_version` table + ordered migration functions). Hashing on content means renames/moves/re-rips never trigger redundant re-analysis.

---

## 7. Tag field mapping (the whole contract with rekordbox)

Write into the fields rekordbox actually reads and exposes as sortable columns. Be format-aware.

| Feature | mp3 (ID3v2.4) | flac / ogg (Vorbis) | m4a (MP4 atom) | rekordbox column |
|---|---|---|---|---|
| BPM | `TBPM` | `BPM` | `tmpo` | BPM (sortable) |
| Key / Camelot | `TKEY` + Camelot in `COMM` | `INITIALKEY` + `COMMENT` | `----:com.apple.iTunes:initialkey` | Key (sortable) |
| Energy (1–10) | `COMM` ("Energy N") | `COMMENT` | `©cmt` | Comments (sortable) |
| Genre | `TCON` | `GENRE` | `©gen` | Genre (sortable) |
| Mood + source playlist | `GRP1` (grouping) | `GROUPING` | `©grp` | Grouping (sortable) |

Notes for the implementer:
- `.wav` files have no usable tag container. On ingest, **transcode WAV → FLAC** (configurable, default on) so they can carry tags; otherwise store analysis only in the DB and warn.
- Energy is a 1–10 integer derived from a documented composite (e.g. loudness + spectral + danceability). Define and document the formula in `docs/analysis.md`.
- Map Essentia's genre/mood tag vocabulary to a small, DJ-friendly controlled vocabulary (configurable mapping table). Don't dump raw model labels.
- Document the one-time rekordbox setup needed so it *trusts* these tags: in rekordbox preferences, enable importing key from file tags and disable rekordbox's own key analysis, then "reload tags" after import.

---

## 8. CLI specification (`selecta <command>`)

| Command | Behaviour |
|---|---|
| `init` | Interactive wizard. Asks: library path, Soulseek login, Spotify creds (or skip), preferred format, folder layout, which analysis features + key backend, schedule vs manual. Writes `settings.yaml`, `watchlist.yaml`, `.env`. |
| `doctor` | Probes the environment (python deps, ffmpeg, sldl binary, keyfinder-cli, Essentia + models, write access to library/db). Prints a table of OK/missing and the exact fix command for each missing item. Exit non-zero if anything required is missing. |
| `add <url\|query>` | Append a Spotify playlist URL or a loose search query to `watchlist.yaml` (with optional `--crate` name and per-source overrides). |
| `sync` | For each watchlist source, invoke `sldl` to download missing tracks; parse results; upsert `tracks` + `playlist_tracks`; record a `sync_runs` row. Honours format/bitrate prefs and `extra_args`. |
| `analyze` | Find tracks with `status=downloaded` (or stale `analyzer_version`); run the analyzer; write `analysis`; set `status=analyzed`. Concurrency-limited; resumable. |
| `tag` | Find `status=analyzed` tracks; write tags via mutagen; set `status=tagged`. |
| `dedup` | Run the dedup pass standalone (also invoked inside `sync`/ingest): collapse duplicates by content hash and normalized artist+title, keeping the preferred (lossless > higher bitrate) copy. |
| `status` | Rich table: counts by status, last sync, failed downloads, untagged/unanalyzed backlog. |
| `run` (alias `all`) | Chain `sync → dedup → analyze → tag`. This is what the scheduler calls. |

Global flags: `--config <dir>`, `--dry-run`, `--verbose`, `--log-file`.

---

## 9. Repository layout to create

```
selecta/
├── pyproject.toml
├── README.md
├── LICENSE                      # AGPL-3.0 full text
├── THIRD_PARTY.md               # every dependency + its license + upstream URL
├── .gitignore                   # excludes .env, data/, bin/, models cache, __pycache__
├── .env.example
├── config/
│   ├── settings.example.yaml
│   └── watchlist.example.yaml
├── src/selecta/
│   ├── __init__.py
│   ├── cli.py                   # Typer app + subcommands
│   ├── config.py                # pydantic models, layered loader, validation
│   ├── db.py                    # SQLite schema, migrations, DAL
│   ├── sync.py                  # sldl wrapper + binary auto-download + index parsing
│   ├── library.py               # ingest, hashing, dedup, wav transcode
│   ├── analyze/
│   │   ├── __init__.py          # Analyzer protocol + default composition
│   │   ├── essentia_backend.py  # tempo + high-level models + Essentia key fallback
│   │   └── keyfinder_backend.py # keyfinder-cli subprocess
│   ├── tag.py                   # mutagen writers, format-aware mapping
│   ├── doctor.py                # environment checks
│   ├── wizard.py                # init wizard
│   └── models_cache.py          # Essentia model auto-fetch + checksum
├── tests/
│   ├── conftest.py              # fixtures incl. a SYNTHETIC audio clip generator
│   ├── test_config.py
│   ├── test_db.py
│   ├── test_sync.py             # sldl mocked
│   ├── test_library.py          # dedup + hashing on fixtures
│   ├── test_analyze.py          # synthetic clip
│   ├── test_tag.py              # round-trip tag read/write
│   ├── test_cli.py
│   └── test_integration.py      # full run with sync mocked
├── docker/
│   ├── Dockerfile
│   └── docker-compose.yml
├── deploy/
│   ├── selecta.service         # systemd
│   ├── selecta.timer           # systemd timer
│   └── com.selecta.plist       # launchd (macOS)
└── docs/
    ├── architecture.md
    ├── configuration.md
    ├── analysis.md              # feature definitions, energy formula, vocab mapping
    └── rekordbox.md             # one-time setup + manual import workflow
```

---

## 10. Build plan — phased, with git & tests

Work phase by phase. **After each phase: run `pytest` (and `ruff`/`mypy`); only commit when green.** Use the given conventional-commit messages. Tag a release at the end.

### Phase 0 — Scaffold & version control
- Create the `selecta/` folder. Run `git init`. Set up `.gitignore` (must exclude `.env`, `data/`, `bin/`, model cache, `__pycache__`, `*.db`).
- Create `pyproject.toml` (package metadata, deps from §5.1, `selecta` console entry point, optional `[spotify]` extra, dev extras).
- Define a single `APP_NAME` constant (in `selecta/__init__.py`) per §5.4 and derive every runtime use of the name from it — do not hardcode `"selecta"` elsewhere.
- Create the empty package tree and `__init__.py` files.
- Add `LICENSE` with the **full AGPL-3.0 text**. Add a short license header convention note.
- Add a README stub (title + one-line description + "WIP").
- **Test:** `python -c "import selecta"` succeeds; `selecta --help` runs (even with stub commands).
- **Commit:** `chore: scaffold project, git, packaging, AGPL-3.0 license`

### Phase 1 — Configuration layer
- Implement `config.py`: pydantic models for settings + watchlist; layered loader (defaults → YAML → env → extra_args) with precedence; friendly validation errors.
- Write `settings.example.yaml`, `watchlist.example.yaml`, `.env.example` covering every option with comments.
- **Test:** loading example files; precedence (env overrides file overrides default); invalid config raises a clear error.
- **Commit:** `feat(config): layered settings + watchlist models with validation`

### Phase 2 — Database layer
- Implement `db.py`: schema from §6, `schema_version` + ordered migrations, typed DAL functions (upsert track, record analysis, membership, sync runs, queries by status).
- **Test:** migrations create all tables; upsert is idempotent on `content_hash`; status transitions; queries.
- **Commit:** `feat(db): sqlite schema, migrations, and data-access layer`

### Phase 3 — Sync (sldl wrapper)
- Implement `sync.py`: detect OS/arch, download the **pinned** sldl release into `bin/` (checksum-verify), render an effective invocation from config + `extra_args`, run it per source, parse output + `_index.csv`, upsert tracks and playlist membership, write a `sync_runs` row. Handle failed downloads gracefully.
- **Test:** sldl invocation fully **mocked** (no network, no real downloads); arg rendering from config; index parsing from a fixture CSV (reuse the structure of a real `_index.csv`); DB upserts. Binary download logic tested against a mocked HTTP layer.
- **Commit:** `feat(sync): sldl auto-download, invocation, and index ingestion`

### Phase 4 — Library & dedup
- Implement `library.py`: ingest downloaded files into the canonical library path with `name_format`; compute content hashes; normalize artist+title (lowercase, preserve remix/edit suffixes); dedup keeping preferred copy (lossless > bitrate); optional WAV→FLAC transcode via ffmpeg.
- **Test:** hashing stability; normalization (e.g. "Bicep Remix" ≠ original); dedup keeps FLAC over MP3; transcode produces a tagged-capable file. Use synthetic fixtures (see Phase 5 generator).
- **Commit:** `feat(library): ingest, content-hash dedup, prefer-lossless, wav transcode`

### Phase 5 — Analyze
- Implement the analyzer protocol + Essentia backend (BPM via RhythmExtractor2013; genre/mood/danceability via pretrained MTG models; energy via the documented composite) + keyfinder-cli backend (subprocess → key → Camelot) with Essentia-key fallback.
- Implement `models_cache.py`: fetch + checksum + cache the Essentia model files on first use.
- Cache results in `analysis`, keyed to the track's content hash; skip already-analyzed unless `analyzer_version` changed.
- **Test fixtures:** `conftest.py` must **generate a short synthetic audio clip** (e.g. a few seconds of tones/noise via numpy + soundfile/ffmpeg) — **never commit or download copyrighted music for tests.** Assert the pipeline returns plausible types/ranges (BPM > 0, a valid Camelot code, energy ∈ 1–10), not exact values. Mock model downloads where possible.
- **Commit:** `feat(analyze): essentia + keyfinder backends, model cache, result caching`

### Phase 6 — Tag
- Implement `tag.py`: format-aware writers per §7; controlled-vocabulary mapping for genre/mood; energy encoding; idempotent (re-tagging is safe).
- **Test:** write-then-read round trip for mp3/flac/m4a synthetic fixtures; correct frames per format; non-destructive to existing unrelated tags.
- **Commit:** `feat(tag): format-aware mutagen writers mapped to rekordbox fields`

### Phase 7 — CLI wiring
- Implement all subcommands in `cli.py` (§8) over the modules above; global flags; `--dry-run`; structured logging.
- **Test:** Typer `CliRunner` for each command's happy path and `--dry-run`; `status` rendering.
- **Commit:** `feat(cli): wire sync/analyze/tag/dedup/status/run commands`

### Phase 8 — doctor & init wizard
- Implement `doctor.py` (§8) and `wizard.py` (interactive `init`).
- **Test:** doctor reports missing vs present deps (dependency probes mocked); wizard writes valid config from scripted inputs.
- **Commit:** `feat(cli): environment doctor and interactive init wizard`

### Phase 9 — Packaging & deployment
- Write `docker/Dockerfile` bundling Python, `essentia-tensorflow`, ffmpeg, keyfinder-cli, and the sldl binary; `docker-compose.yml` mounting `/config`, `/data` (library), and the SQLite db; document the image is large due to TensorFlow.
- Write `deploy/` systemd service+timer and launchd plist that call `selecta run` on an interval.
- Document the native `uv`/`pip` install path.
- **Test:** `docker build` succeeds (if Docker is available in the build env; otherwise lint the Dockerfile and note it must be validated manually). Validate compose file syntax.
- **Commit:** `feat(deploy): Dockerfile, compose, systemd/launchd timers`

### Phase 10 — Documentation & licensing
- Write the full `README.md`: overview, the §4 architecture diagram (ASCII), prerequisites (§5.2), install (Docker + native), quickstart (`init` → `run`), config reference, CLI reference, the **rekordbox one-time setup + manual import** workflow, scheduling, troubleshooting, a **Legal & licensing** section (AGPL-3.0 implications + the plain-language note that downloading copyrighted tracks is the user's responsibility and to be a good Soulseek citizen).
- Write `THIRD_PARTY.md` listing every dependency with its license and upstream URL — at minimum: Essentia (AGPL-3.0), sldl/sockseek (verify its license from its repo and record it), keyfinder-cli + libKeyFinder (GPL), ffmpeg (LGPL/GPL), mutagen (GPL-2.0+), and the permissively-licensed Python deps. Note which are bundled in the image vs fetched at runtime.
- Write the `docs/` pages (architecture, configuration, analysis with the energy formula + vocab map, rekordbox).
- **Test:** a docs link/Markdown lint pass if tooling available; otherwise manual review.
- **Commit:** `docs: README, third-party licensing, and docs/ guides`

### Phase 11 — Integration & release
- Write `tests/test_integration.py`: a full `run` with `sync` mocked to drop a synthetic fixture file into the library, then real dedup → analyze → tag, asserting end state in the DB and on disk.
- Ensure `pytest`, `ruff`, `mypy` all pass. Add a `Makefile`/`justfile` or `pyproject` scripts for `lint`, `test`, `run`.
- **Commit:** `test: end-to-end integration run (sync mocked)`
- **Tag:** `git tag v0.1.0` and a final `chore(release): v0.1.0`.

---

## 11. Testing strategy (must-haves)

- **No copyrighted audio in the repo or tests.** Generate synthetic clips at test time. This is a hard rule.
- **No real network calls in tests:** mock sldl, the binary/model downloads, and any Spotify calls.
- Unit tests per module + one integration test. Aim for meaningful coverage of config precedence, dedup logic, tag round-trips, and status transitions — the places bugs actually hurt.
- Tests must pass offline and in CI. If you add CI (optional), a GitHub Actions workflow running `ruff`, `mypy`, `pytest` is welcome but keep heavy native deps (Essentia/ffmpeg) behind markers so the core suite stays fast.

---

## 12. Security & secrets

- Credentials (`SLSK_USER`, `SLSK_PASS`, `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`) live in `.env` (gitignored) or the OS keyring — **never** in YAML, code, logs, or shell history.
- The wizard must not echo secrets to the terminal or write them to the command line.
- Document explicitly: do not pass Soulseek credentials as CLI flags (they leak into shell history); `selecta` reads them from `.env`. `.env.example` shows the variable names with empty values.

---

## 13. Definition of done

- [ ] `git clone` → `docker compose up` (with a filled `.env` + edited `watchlist.yaml`) runs `selecta run` and produces tagged files in the mounted library.
- [ ] Native path: `uv sync` → `selecta init` → `selecta doctor` (all green) → `selecta run` works on Ubuntu.
- [ ] Re-running `run` does no redundant work (incremental).
- [ ] `selecta status` accurately reflects pipeline state.
- [ ] All tests pass offline; lint and type-check clean.
- [ ] `LICENSE` (AGPL-3.0) and `THIRD_PARTY.md` present and accurate.
- [ ] README + docs cover install, config, the rekordbox manual workflow, and legal notes.
- [ ] Clean git history with the phase commits above and a `v0.1.0` tag.

---

## 14. Future (not v0.1, but design to allow)
- Beatgrid/cue generation; optional `rekordbox.xml` export.
- A `transfer` module (Syncthing/rsync) to push the library to the DJ machine.
- Mixed In Key backend behind the existing analyzer interface (macOS).
- A thin agent/skill wrapper over the CLI for natural-language operation (the "Hermes skill" idea).
- Smart-crate generation (e.g. "124–128 BPM, sunset energy") from the analysis DB.

---

## 15. On-the-go ingestion (v0.2)

**Purpose:** keep the crate filling without manual work — capture tracks from anywhere and have them flow into the pipeline automatically. Two **pull-based** channels feed one shared queue, with global deduplication.

**Hard constraint (settled):** everything is **outbound-only**. No inbound ports, no port-forwarding, no public endpoint, no phone app, no Tailscale. A home-NAT machine must never need to be reachable from the internet.

### 15.1 Channels (both pull-based)

**A. Watched Spotify playlists (a set, not one).**
- The watchlist is a *set* of Spotify playlists, all polled on the scheduled `run`.
- For each playlist: read its current tracks (via `spotipy`, or `sldl`'s Spotify input), diff against the library + queue, enqueue what's missing, and record per-playlist membership in `playlist_tracks`.
- One playlist may be designated a convenient "inbox" you add to on the go, but **any number** of playlists are polled with dedup across all of them.
- Uses Spotify **playlist read** only (not deprecated). Requires Spotify creds in `.env`.

**B. Telegram bot.**
- A long-running listener on the box uses Telegram's `getUpdates` **long-poll** — outbound only, **no inbound ports**.
- Accepts: links (Spotify or other), freeform `artist – title`, and forwarded shares. This is the path for **obscure / non-Spotify** tracks.
- Replies with status: `queued → searching → got it (FLAC) / not found — try desperate mode?`.
- Must enforce a **chat-ID allowlist** so it only responds to the owner.

### 15.2 Deduplication (cross-playlist and cross-channel)
Mostly inherent from v0.1: `tracks.content_hash` UNIQUE + `playlist_tracks` many-to-many means a track in N playlists/channels is one file with N membership rows. The **one addition** is a **pre-search dedup**:
- Before enqueuing/searching, normalize the candidate's artist+title (lowercase, preserve remix/edit suffixes) and match against existing `tracks` and pending `queue` rows. If present, **skip the Soulseek search** and just add the playlist membership.
- Net: dedup at three points — pre-search (don't fetch), content-hash (identical re-download), prefer-lossless (collapse format dupes).

### 15.3 Queue
Add a `queue` table and an `enqueue` command.

| `queue` column | Notes |
|---|---|
| `id` | pk |
| `source_channel` | `spotify_poll` \| `telegram` \| `cli` |
| `raw_input` | original text/URL submitted |
| `resolved_artist`, `resolved_title` | filled by parser/agent |
| `spotify_uri` | nullable |
| `status` | `pending` → `resolving` → `enqueued` → `downloading` → `done` \| `failed` \| `duplicate` |
| `requested_at`, `note` | timestamp + freeform (e.g. failure reason) |

- `selecta enqueue <url|query> [--from telegram|cli]` inserts a `pending` row.
- `run` drains `pending`: resolve → pre-search dedup → `sldl` → update status. Fully idempotent.

### 15.4 Always-on listener service
- `selecta listen` — the Telegram listener — runs as **its own `systemd` service**, separate from the `run` timer. On each message: enqueue → optionally trigger an immediate `run` (or let the timer pick it up) → reply with status.
- **Spotify polling needs no new service** — it's a step inside the scheduled `run` (poll watched playlists → enqueue the diff).

### 15.5 The agent (optional layer behind Telegram)
- An LLM front-end that turns messy input into a clean enqueue: resolve freeform/forwarded input to artist/title or a Spotify URI, disambiguate (`did you mean X or Y?`), enqueue, trigger a run, and report back. For tricky tracks, surface Soulseek candidates (from `sldl`'s `--print`/json output) and let the user choose; offer a desperate-mode retry on misses.
- It **only calls the `selecta` CLI/queue** — the deterministic pipeline stays the source of truth. Implement as a **thin, optional client** (Claude via API, or a Hermes/Claude skill), behind a feature flag — never embedded in the core.
- The bot must work **without** the LLM: links and `artist – title` parse deterministically; the agent only adds fuzzy resolution and candidate selection.

### 15.6 New secrets (add to `.env.example`, keep gitignored)
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_ALLOWED_CHAT_IDS` (comma-separated allowlist)
- (Spotify creds already specified in v0.1.)

### 15.7 Build phases (continue the §10 sequence)
- **Phase 12 — Queue + multi-playlist polling.** `queue` table + migration; `enqueue` command; Spotify multi-playlist poll step inside `run`; pre-search dedup. Tests: Spotify read mocked, dedup logic on fixtures. **Commit:** `feat(ingest): queue, multi-playlist polling, cross-playlist dedup`
- **Phase 13 — Telegram listener.** `selecta listen` service; deterministic parsing (links + `artist – title`); chat-ID allowlist; status replies; `systemd` unit. Tests: Telegram API mocked. **Commit:** `feat(ingest): telegram long-poll listener with status replies`
- **Phase 14 — Agent client (optional).** Thin LLM client over the CLI for fuzzy resolution + Soulseek candidate selection; behind a feature flag. Tests: LLM mocked. **Commit:** `feat(agent): natural-language ingest client over the selecta CLI`

### 15.8 Non-goals (v0.2)
- No inbound HTTP API or webhooks (would require a tunnel/exposed port).
- No phone app, no Tailscale, no push notifications. Near-real-time via long-poll + immediate `run` trigger is sufficient.
