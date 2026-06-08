# Verification TODO

Items that need **real values or confirmation** before production use. They were
left as centralized placeholders because the build environment had no network
egress. Each points at the single place to edit. Check them off as you go.

## sldl downloader (`src/selecta/sync.py`) — ✅ verified against sockseek v2.6.0

Verified against the upstream repo + release + README CLI reference (2026-06).

- [x] `SLDL_REPO` — canonical repo is now **`fiso64/sockseek`** (slsk-batchdl →
      sldl → sockseek; the old name 301-redirects).
- [x] `SLDL_RELEASE` — pinned to **`v2.6.0`** (latest release).
- [x] Asset names — reconciled to the real release assets via `_ASSET_BY_TARGET`:
      `sldl_linux-x64.zip`, `sldl_linux-arm.zip`, `sldl_osx-x64.zip`,
      `sldl_osx-arm64.zip`, `sldl_win-x86.zip`. **There is no `win-x64` or
      `linux-arm64` build** — the old code generated those (a real bug, fixed);
      aarch64-Linux now raises a clear `SldlError`, and Windows uses the x86 build.
- [x] CLI flags `--input/--path/--index-path/--pref-format/--min-bitrate` — all
      confirmed present in the sockseek v2.6.0 README CLI reference.
- [x] Credential mechanism — sockseek does **not** read `SLSK_USER`/`SLSK_PASS`
      from the environment. It reads `username`/`password` from a config file (or
      `--user`/`--pass` argv). Argv is forbidden for secrets (§12), so credentials
      are now written to a throwaway **0600** config file and passed via `--config`,
      then deleted (`_write_credential_config`/`_remove_credential_config`).
- [ ] Optional: pin the per-platform asset SHA-256 and pass it to
      `ensure_sldl(expected_sha256=…)`. Asset checksums change per release and are
      not published as a single value, so this stays opt-in.

## Essentia models (`src/selecta/models_cache.py`) — ✅ wired

`REQUIRED_MODELS` now holds real model-zoo URLs + SHA-256 checksums (verified by
download, 2026-06): the shared `discogs-effnet-bs64` embedding model, the
`genre_discogs400` head (+ its label JSON), the `danceability` head, and six
binary `mood_*` heads.

- [x] `genre_discogs` — real `url` + `sha256` (+ label metadata JSON).
- [x] `mood` — real `url` + `sha256` for six binary mood heads.
- [x] `danceability` — real `url` + `sha256`.
- [x] Wire the actual `TensorflowPredict*` calls in
      `analyze/essentia_backend.py::EssentiaModels` — two-stage EffNet embedding →
      `TensorflowPredict2D` heads, reduced by mean; pure label-selection helpers
      unit-tested, the native run gated behind `@pytest.mark.native`.
- [x] Confirm the model **license**: Essentia MTG models are **CC BY-NC-SA 4.0**
      (non-commercial) — recorded in `THIRD_PARTY.md`. Confirm this is acceptable
      for your use before any commercial deployment.
- [x] **Live-verified**: `essentia-tensorflow` installs on Python 3.12 (dev build
      `2.1-beta6-dev`), and the two-stage pipeline runs end-to-end on a synthetic
      clip producing plausible genre/mood/danceability/energy — see the
      `@pytest.mark.native` tests in `tests/test_analyze.py` (run with
      `pytest -m native`). Empty-embedding (too-short clip) case handled gracefully.

## keyfinder-cli (optional, key backend)

- [ ] `keyfinder-cli` is **not** in the Ubuntu/Debian apt repos — `doctor` and the
      README now point at the upstream source build
      (github.com/evanpurkhiser/keyfinder-cli) / `brew install keyfinder-cli` on
      macOS. Install it if you want the keyfinder key backend; otherwise the
      pipeline falls back to Essentia's `KeyExtractor` (`analysis.key_backend:
      essentia`). Not installed in this environment.

## Licenses (`THIRD_PARTY.md`) — ✅ verified 2026-06

- [x] sockseek (formerly slsk-batchdl) — **AGPL-3.0** (was assumed GPL-3.0;
      subprocess aggregation, so no reach into our code regardless).
- [x] keyfinder-cli (`evanpurkhiser/keyfinder-cli`) — **GPL-3.0**;
      libKeyFinder (`mixxxdj/libkeyfinder`) — **GPL-3.0**.
- [x] mutagen — **GPL-2.0-or-later** (confirmed via package metadata, 1.47.0).
- [x] spotipy — **MIT** (confirmed via package metadata, 2.26.0).

## v0.2 secrets

- [ ] `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_CHAT_IDS` in `.env` once the
      Telegram listener (Phase 13) is in use.
