# Configuration

Three files live in the config directory (default: `~/.config/selecta/`, or
`--config <dir>`, or `SELECTA_CONFIG_DIR`):

| File | Contents | Tracked? |
|---|---|---|
| `settings.yaml` | App preferences | example committed |
| `watchlist.yaml` | Playlists / queries to poll | example committed |
| `.env` | Credentials only | **gitignored** |

Data (the SQLite db, downloaded sldl binary, model cache, logs) lives in the
data dir (default `~/.local/share/selecta/`, or `--data`, or `SELECTA_DATA_DIR`).

## Precedence

```
explicit overrides  >  SELECTA_<SECTION>__<FIELD> env  >  settings.yaml  >  defaults
```

Example: `SELECTA_SCHEDULE__INTERVAL_MINUTES=15` overrides the file's value.

## `settings.yaml`

```yaml
library:
  path: /data/library          # REQUIRED — root of the canonical library
  name_format: "{artist} - {title}"   # tokens: {artist}{title}{album}{key}{bpm}; "/" makes subdirs
  transcode_wav_to_flac: true  # .wav has no tag container

sync:
  preferred_format: flac       # flac | mp3 | m4a | ogg | any
  fallback_formats: [flac, mp3]
  min_bitrate_kbps: 320
  sldl_release: null           # null = build-time pinned default
  extra_args: []               # raw sldl flags, appended last (highest precedence)

analysis:
  bpm: true
  key: true
  energy: true
  genre: true
  mood: true
  key_backend: keyfinder       # keyfinder | essentia
  analyzer_version: "1"        # bump to force re-analysis

schedule:
  mode: manual                 # manual | timer
  interval_minutes: 360

tagging:
  genre_vocab: {}              # lower-cased raw label -> DJ label (merges over defaults)
  mood_vocab: {}
```

Unknown keys are rejected with a clear error (typos surface loudly). A missing
required field (e.g. `library.path`) reports exactly which field and why.

## `watchlist.yaml`

```yaml
entries:
  - source: https://open.spotify.com/playlist/...
    name: Inbox
    crate: inbox
  - source: "Bicep - Glue"
    overrides:                 # per-source, merged over `sync`
      preferred_format: flac
```

Manage it by hand or via `selecta add <url|query> --crate <name>`.

## `.env` (secrets only — PRD §12)

```
SLSK_USER=          SLSK_PASS=
SPOTIFY_CLIENT_ID=  SPOTIFY_CLIENT_SECRET=
TELEGRAM_BOT_TOKEN= TELEGRAM_ALLOWED_CHAT_IDS=   # v0.2
```

Never put secrets in YAML, never pass them as CLI flags (shell history), never
commit `.env`. The `init` wizard writes it `0600`.
