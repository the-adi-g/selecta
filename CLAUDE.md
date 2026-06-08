# CLAUDE.md — working instructions for this repo

This file is your standing orders. **`selecta-PRD.md` is the source of truth** for what to build and the phased build plan — read it before starting and follow it top to bottom. This file is the short list of rules that apply to *every* session and commit.

## What this is
`selecta` — a CLI that automates a DJ music pipeline: Spotify/loose tracks → Soulseek download (external `sldl`) → deduplicated local library → Essentia + keyfinder-cli analysis (BPM, key/Camelot, energy, genre, mood) → tags written into files with mutagen → manual rekordbox import. State lives in SQLite. Linux-first, macOS supported.

## Golden rules (do not break these)
1. **Test before you commit.** Run `pytest`, `ruff`, and `mypy`. Only commit when all are green. One logical change per commit, conventional-commit messages (the PRD §10 gives the exact messages per phase).
2. **No copyrighted audio anywhere.** Tests must generate *synthetic* clips at runtime — never commit, download, or fetch real music for tests or fixtures. This is non-negotiable.
3. **No real network in tests.** Mock sldl, the sldl/model downloads, and any Spotify calls. The suite must pass offline.
4. **Secrets never touch git.** Credentials live only in `.env` (gitignored) or the OS keyring — never in YAML, code, logs, CLI flags, or commits. Confirm `.env`, `data/`, `bin/`, `*.db`, and the model cache are in `.gitignore`.
5. **License discipline (AGPL-3.0).** The repo is AGPL-3.0 because Essentia is *imported*. Tools that we *import* must be AGPL-compatible. Copyleft CLIs (`sldl`, `keyfinder-cli`) are only ever invoked as **subprocesses** (aggregation) — never imported or vendored as source. Before adding any dependency, check its license and add it to `THIRD_PARTY.md`.
6. **Idempotency is a feature.** Every command must be safe to re-run and must skip already-done work (content-hash keyed). Re-running `run` should do nothing if nothing changed.
7. **Don't automate rekordbox.** It has no headless import API. The pipeline's job ends at tagged files on disk; the rekordbox step is manual and documented only.

## Commands
Expose these via `pyproject` scripts (or a `justfile`/`Makefile`) and keep them working:
- `just lint` → `ruff check .`
- `just typecheck` → `mypy src`
- `just test` → `pytest`
- `just run` → `selecta run`

Heavy native-dependency tests (Essentia/ffmpeg) go behind a pytest marker so the core suite stays fast and CI-friendly.

## Architecture at a glance
`sync` (sldl wrapper) → `library` (ingest + content-hash dedup, prefer-lossless) → `analyze` (pluggable backends behind a protocol: Essentia default + keyfinder-cli for key) → `tag` (format-aware mutagen, mapped to the rekordbox-readable fields). Config is layered: defaults → `settings.yaml` → `watchlist.yaml` → `.env` → `extra_args` passthrough. See PRD §4–§9 for the full spec, data model, and tag mapping.

## Gotchas specific to this project
- **sldl was renamed** (slsk-batchdl → sldl → sockseek). Pin a release and centralise the binary name/URL in one constant so a future rename is a one-line change. Don't make users install it — auto-download into `bin/`.
- **Never hardcode the project name.** `selecta` lives structurally only in `pyproject.toml` and the `src/selecta/` dir; every runtime use (CLI name, config/data dirs, db/log paths, log prefixes, service/image names) derives from a single `APP_NAME` constant. No bare `"selecta"` string literals scattered through modules (see PRD §5.4).
- **Spotify audio-features are dead** (deprecated Nov 2024). Spotify is used *only* to list playlist tracks; every audio feature comes from local analysis. Don't add any code path that calls `audio-features`/`audio-analysis`.
- **`.wav` has no tag container.** Transcode WAV → FLAC on ingest (configurable, default on) or analysis can't be tagged into the file.
- **Energy/mood have no native rekordbox field** — they ride in Comments/Grouping. Keep the genre/mood vocabulary mapped to a small DJ-friendly controlled set, not raw model labels.
- **Essentia models are fetched at runtime**, checksum-verified and cached — not committed.

## When in doubt
Re-read the relevant PRD section before improvising. If the PRD and reality conflict (e.g. a pinned sldl flag changed), note it in your commit message and the README, pick the sensible default, and keep going.
