# CLAUDE.md — working instructions for this repo

This file is your standing orders — the short list of rules that apply to *every* session and commit. The **README** describes what the tool does today; **`FUTURE.md`** holds deferred/removed ideas.

## Golden rules (do not break these)
1. **Test before you commit.** Run `pytest`, `ruff`, and `mypy`. Only commit when all are green. One logical change per commit, conventional-commit messages.
2. **No copyrighted audio anywhere.** Tests must generate *synthetic* clips at runtime — never commit, download, or fetch real music for tests or fixtures. This is non-negotiable.
3. **No real network in tests.** Fake sockseek, its binary download, and every Spotify call. The suite must pass offline.
4. **Secrets never touch git.** Credentials live only in `.env` (gitignored) or the OS keyring — never in YAML, code, logs, CLI flags, or commits. Confirm `.env`, `data/`, `bin/`, and `*.db` are in `.gitignore`.
5. **License discipline (AGPL-3.0).** Tools that we *import* must be AGPL-compatible. Copyleft CLIs (`sockseek`) are only ever invoked as **subprocesses** (aggregation) — never imported or vendored as source. Before adding any dependency, check its license and add it to `LICENSES.md`.
6. **Idempotency is a feature.** Every command must be safe to re-run and must skip already-done work. Re-running `run` should do nothing if nothing changed.
7. **selecta owns only what it downloaded.** The ledger holds Spotify tracks and the files selecta fetched for them. Never adopt, move, dedup against, or delete a file that isn't in the ledger — the library folder may hold anything else.
8. **Dedup in code, before downloading.** Match Spotify id → ISRC → normalized primary artist+title against the ledger; only never-seen recordings become `wanted`. sockseek gets an explicit CSV of wanted tracks, never a playlist URL to expand.
9. **Quality floor: FLAC, or MP3 ≥ 320 kbps.** Never lower it, not even on retries; loosen the search instead. The floor is re-checked on the downloaded file.

## Commands
The `justfile` is the task runner and the source of truth for the gate. Tests use `FakeSpotify` / `FakeSockseek` from `tests/conftest.py`; anything needing a native tool goes behind the `native` pytest marker.

## Architecture at a glance
`sync` = reconcile → poll (`catalog.py`) → one sockseek run (`sync.py`) → ingest: tag + file (`library.py`); `run` adds dedup. Track lifecycle: `wanted → downloaded → ready`. Config precedence, lowest to highest: defaults → `settings.yaml` → `watchlist.yaml` → `.env` → `extra_args` passthrough. See `docs/`.

## Gotchas specific to this project
- **sldl was renamed** (slsk-batchdl → sldl → sockseek). Pin a release and centralise the binary name/URL in one constant so a future rename is a one-line change. Don't make users install it — auto-download into `bin/`.
- **Never hardcode the project name.** `selecta` lives structurally only in `pyproject.toml` and the `src/selecta/` dir; every runtime use (CLI name, config/data dirs, db/log paths, log prefixes, service/image names) derives from a single `APP_NAME` constant. No bare `"selecta"` string literals scattered through modules.
- **Spotify audio-features are dead** (deprecated Nov 2024). Spotify supplies track metadata only (id, ISRC, artists, title, album, length). Don't add any code path that calls `audio-features`/`audio-analysis`.
- **sockseek reports by query, not by file.** Its index rows carry the CSV query values (`song.Query.*`), which is how results map back to ledger rows. Never put an `id`/`uri` column in the request CSV — sockseek reads those as a YouTube id.
- **sockseek's `--min-bitrate` admits files of unknown bitrate** (peers that don't advertise it). That's why the floor is enforced again on the file.

## When in doubt
Re-read the relevant docs/ page (or the module's tests) before improvising. If docs and reality conflict (e.g. a pinned sockseek flag changed upstream), note it in your commit message, fix the docs in the same commit, and keep going.
