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

## Essentia models (`src/selecta/models_cache.py`)

`REQUIRED_MODELS` has placeholder URLs and empty checksums (verification skipped
while empty). Supply real values from the Essentia MTG model zoo.

- [ ] `genre_discogs` — real `url` + `sha256`.
- [ ] `mood` — real `url` + `sha256`.
- [ ] `danceability` — real `url` + `sha256`.
- [ ] Confirm the model **license** (CC BY-NC-SA / model-zoo terms) and whether
      non-commercial restrictions affect your use (note in `THIRD_PARTY.md`).
- [ ] Wire the actual `TensorflowPredict*` calls in
      `analyze/essentia_backend.py::EssentiaModels` (the `_predict_*` stubs return
      `None`).

## Licenses (`THIRD_PARTY.md`)

Confirm each entry marked *(verify)*:

- [ ] sldl / slsk-batchdl / sockseek license (drives our copyleft posture).
- [ ] keyfinder-cli + libKeyFinder license.
- [ ] mutagen license (GPL-2.0-or-later assumed).
- [ ] spotipy license (MIT assumed).

## v0.2 secrets

- [ ] `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_CHAT_IDS` in `.env` once the
      Telegram listener (Phase 13) is in use.
