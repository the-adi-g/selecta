# CLAUDE.md — working instructions for this repo

This file is your standing orders — the short list of rules that apply to *every* session and commit. The **README** describes what the tool does today; **`FUTURE.md`** holds deferred/removed ideas.

## Golden rules (do not break these)
1. **Test before you commit.** Run `pytest`, `ruff`, and `mypy`. Only commit when all are green. One logical change per commit, conventional-commit messages.
2. **No copyrighted audio anywhere.** Tests must generate *synthetic* clips at runtime — never commit, download, or fetch real music for tests or fixtures. This is non-negotiable.
3. **No real network in tests.** Mock sldl, the sldl/model downloads, and any Spotify calls. The suite must pass offline.
4. **Secrets never touch git.** Credentials live only in `.env` (gitignored) or the OS keyring — never in YAML, code, logs, CLI flags, or commits. Confirm `.env`, `data/`, `bin/`, `*.db`, and the model cache are in `.gitignore`.
5. **License discipline (AGPL-3.0).** The repo is AGPL-3.0 because Essentia is *imported*. Tools that we *import* must be AGPL-compatible. Copyleft CLIs (`sldl`, `keyfinder-cli`) are only ever invoked as **subprocesses** (aggregation) — never imported or vendored as source. Before adding any dependency, check its license and add it to `LICENSES.md`.
6. **Idempotency is a feature.** Every command must be safe to re-run and must skip already-done work (content-hash keyed). Re-running `run` should do nothing if nothing changed.
7. **Don't automate rekordbox.** It has no headless import API. The pipeline's job ends at tagged files on disk; the rekordbox step is manual and documented only.

## Commands
The `justfile` is the task runner and the source of truth for the gate. Heavy native-dependency tests (Essentia/ffmpeg) go behind the `native` pytest marker so the core suite stays fast and CI-friendly.

## Architecture at a glance
Config precedence is layered, lowest to highest: defaults → `settings.yaml` → `watchlist.yaml` → `.env` → `extra_args` passthrough. See `docs/` for configuration, analysis, and the rekordbox tag mapping.

## Gotchas specific to this project
- **sldl was renamed** (slsk-batchdl → sldl → sockseek). Pin a release and centralise the binary name/URL in one constant so a future rename is a one-line change. Don't make users install it — auto-download into `bin/`.
- **Never hardcode the project name.** `selecta` lives structurally only in `pyproject.toml` and the `src/selecta/` dir; every runtime use (CLI name, config/data dirs, db/log paths, log prefixes, service/image names) derives from a single `APP_NAME` constant. No bare `"selecta"` string literals scattered through modules.
- **Spotify audio-features are dead** (deprecated Nov 2024). Spotify is used *only* to list playlist tracks; every audio feature comes from local analysis. Don't add any code path that calls `audio-features`/`audio-analysis`.
- **`.wav` has no tag container, and `.aiff` usually has a broken one** (DJ tools emit a zero-length `ID3 ` chunk that no reader will parse). Both transcode to FLAC on ingest — lossless, smaller, universally readable — via `library.transcode_to_flac` (default on), or analysis can't be tagged into the file.
- **Energy/mood have no native rekordbox field** — they ride in Comments/Grouping. Keep the genre/mood vocabulary mapped to a small DJ-friendly controlled set, not raw model labels.
- **Essentia models are fetched at runtime**, checksum-verified and cached — not committed.

## When in doubt
Re-read the relevant docs/ page (or the module's tests) before improvising. If docs and reality conflict (e.g. a pinned sockseek flag changed upstream), note it in your commit message, fix the docs in the same commit, and keep going.
