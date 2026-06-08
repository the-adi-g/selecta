# Verification TODO

Items that need **real values or confirmation** before production use. They were
left as centralized placeholders because the build environment had no network
egress. Each points at the single place to edit. Check them off as you go.

## sldl downloader (`src/selecta/sync.py`)

The repo/release/asset names and CLI flags are educated guesses. Verify against
the current upstream release and update the constants at the top of `sync.py`.

- [ ] `SLDL_REPO` — confirm the canonical repo (slsk-batchdl → sldl → "sockseek").
- [ ] `SLDL_RELEASE` — pin a specific, existing release tag.
- [ ] Asset names in `detect_platform()` (`sldl_linux-x64.zip`, `sldl_osx-arm64.zip`,
      `sldl_win-x64.zip`, …) — confirm they match the release's actual assets.
- [ ] CLI flags `_FLAG_INPUT/_FLAG_PATH/_FLAG_INDEX/_FLAG_FORMAT/_FLAG_MIN_BITRATE`
      — confirm sldl's real flag names.
- [ ] Credential mechanism: confirm sldl reads `SLSK_USER`/`SLSK_PASS` from the
      environment (currently passed via `Invocation.env`, never argv). If it needs
      a config file instead, adjust `render_invocation` / `_default_runner`.
- [ ] Optional: pin the asset SHA-256 and pass it to `ensure_sldl(expected_sha256=…)`.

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
