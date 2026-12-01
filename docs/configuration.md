# Configuration

selecta reads four layers, lowest to highest precedence:

1. built-in defaults
2. `settings.yaml` (and `watchlist.yaml` for the playlists)
3. `SELECTA_<SECTION>__<FIELD>` environment variables (scalars only)
4. `sync.extra_args` — raw flags appended last to every sockseek invocation

Unknown keys are rejected, so a typo fails loudly instead of being ignored.
The config and data directories default to `~/Library/Application Support/selecta`
on macOS and the XDG dirs on Linux; override with `--config` / `--data` or
`SELECTA_CONFIG_DIR` / `SELECTA_DATA_DIR`.

## settings.yaml

```yaml
library:
  path: /data/library          # REQUIRED. Where downloaded tracks are filed.
  name_format: "{artist} - {title}"   # tokens: {artist} {title} {album}; "/" makes subfolders

sync:
  preferred_format: flac       # flac | mp3 — ranking only; both are accepted
  min_bitrate_kbps: 320        # MP3 floor, re-checked on the file. Cannot go below 320.
  length_tolerance_s: 3        # seconds a file may differ from Spotify's length; -1 disables
  sldl_release: null           # override the pinned sockseek release
  extra_args: []               # e.g. ["--fast-search"]

schedule:
  mode: manual                 # manual | timer (read by the systemd/launchd units)
  interval_minutes: 360        # also how often `app` checks while open (dashboard: 1-24 hours)
  fetch_on_open: true          # `app` checks for new music as soon as it opens
```

Only **FLAC** and **MP3** are ever accepted (`--format flac,mp3`). Names in
`name_format` come from Spotify: `{artist}` is every credited artist joined
with ", ".

Downloads land in `<library>/.incoming/` first and are moved into place once
their tags are written.

## watchlist.yaml

```yaml
entries:
  - source: https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M
    name: Inbox                # optional; defaults to the Spotify playlist name
```

Manage it with `selecta add` / `selecta unwatch` rather than by hand.

## .env (secrets)

```
SLSK_USER=...
SLSK_PASS=...
SPOTIFY_CLIENT_ID=...
SPOTIFY_CLIENT_SECRET=...
SPOTIFY_REFRESH_TOKEN=...      # written by `selecta spotify-auth`
```

Secrets live only here (mode 0600) — never in YAML, CLI flags, or logs. The
Soulseek login reaches sockseek through a throwaway 0600 config file that is
deleted when the run ends.

## Data directory

| Path | What |
|---|---|
| `pipeline.db` | the SQLite ledger |
| `bin/sockseek-<version>` | the pinned downloader |
| `_request.csv`, `_download_index.csv` | the last run's request and sockseek's report |
| `logs/` | when `--log-file` points there |
