# Troubleshooting

Run `selecta doctor` first — it probes every dependency and prints the exact fix
for anything missing or misconfigured. Most issues below are also surfaced there.

## Environment & dependencies

**`doctor` says `ffmpeg` missing**
: `sudo apt install ffmpeg` (Linux) or `brew install ffmpeg` (macOS). ffmpeg is
  required — it decodes audio and transcodes WAV → FLAC.

**`analyze` errors about Essentia / "essentia-tensorflow is not installed"**
: Install the analysis extra: `pip install 'selecta[analysis]'` (or
  `uv pip install -e '.[analysis]'`). It's heavy — it pulls in TensorFlow — which
  is why it's optional. The Docker image bundles it.

**No key / Camelot on tracks**
: The default key backend is `keyfinder-cli`, which is **not** in the apt repos.
  Either install it (`brew install keyfinder-cli` on macOS, or build from
  [source](https://github.com/evanpurkhiser/keyfinder-cli)), or set
  `analysis.key_backend: essentia` in `settings.yaml` to use Essentia's built-in
  key detection instead (no extra install).

**First `sync` fails to download the sldl binary**
: `sync` auto-downloads a pinned `sldl` release into `<data>/bin/` on first use.
  This needs network egress. Behind a proxy/firewall, pre-place the binary there
  yourself, or check the pinned release in `src/selecta/sync.py`.

**First `analyze` is slow / downloads a lot**
: The Essentia models (embedding + genre/mood/danceability heads, ~25 MB) are
  fetched, checksum-verified, and cached under `<data>/models/` on first run.
  Subsequent runs reuse the cache.

## Behaviour

**Spotify returns 403 on audio features**
: Expected — selecta **never** calls the audio-features endpoint (Spotify
  deprecated it in Nov 2024). Spotify is read only for playlist *track listings*;
  every audio feature comes from local analysis.

**My `.wav` files have no tags after tagging**
: WAV has no tag container. selecta transcodes WAV → FLAC on ingest by default
  (`library.transcode_wav_to_flac: true`). If you disable it, analysis is stored
  in the database but cannot be written into the file.

**Re-running `run` seems to do nothing**
: That's by design — every command is idempotent and content-hash keyed. A re-run
  that finds nothing new is a no-op. Bump `analysis.analyzer_version` to force
  re-analysis, or delete a track's row to reprocess it.

**Genre/mood/energy are empty but BPM and key are set**
: The high-level features need the Essentia analysis extra and its models (see
  above). BPM and key can come from lighter backends, so they may populate first.

**rekordbox shows its own key instead of my Camelot code**
: rekordbox re-analysed the track. See [rekordbox.md](rekordbox.md): disable
  rekordbox's own key analysis (or set it to read from tags), then **Reload Tags**.

## Config & secrets

**`Config error` / friendly validation message on startup**
: Your `settings.yaml`/`watchlist.yaml` has an invalid value. The message names
  the field and the allowed values. Re-run `selecta init` to regenerate a valid
  file, or see [configuration.md](configuration.md).

**Credentials not picked up**
: Soulseek/Spotify credentials live in `.env` (or the OS keyring) — never in YAML
  and never as CLI flags. Confirm `.env` sits in your config dir and is `0600`.
  `selecta doctor` reports whether Soulseek credentials are present.
