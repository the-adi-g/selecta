# Configuration

Three files live in the config directory (default: `~/.config/selecta/` on
Linux, `~/Library/Application Support/selecta/` on macOS; override with
`--config <dir>` or `SELECTA_CONFIG_DIR`):

| File | Contents | Tracked? |
|---|---|---|
| `settings.yaml` | App preferences | example committed |
| `watchlist.yaml` | Spotify playlists to poll | example committed |
| `.env` | Credentials only | **gitignored** |

Data (the SQLite db, the sockseek binary, model cache, logs) lives in the data
dir (default `~/.local/share/selecta/`, or `--data`, or `SELECTA_DATA_DIR`).

## Precedence

```
explicit overrides  >  SELECTA_<SECTION>__<FIELD> env  >  settings.yaml  >  defaults
```

Example: `SELECTA_SCHEDULE__INTERVAL_MINUTES=15` overrides the file's value.

## `settings.yaml`

```yaml
library:
  path: /data/library          # REQUIRED — root of the canonical library
  name_format: "{artist} - {title}"   # tokens: {artist}{title}{album}; "/" makes subdirs
  transcode_to_flac: true      # .wav/.aiff can't hold tags reliably -> FLAC
  inbox_path: null             # optional watched folder: drop audio files there and
                               # every `run` imports them (keep it OUTSIDE library.path)

sync:
  preferred_format: flac       # flac | mp3 | m4a | ogg | any
  min_bitrate_kbps: 320
  sldl_release: null           # null = build-time pinned sockseek default
  extra_args: []               # raw sockseek flags, appended last (highest precedence)
                               # e.g. ["--fast-search", "--desperate", "--no-progress"]

analysis:
  bpm: true
  key: true
  energy: true
  genre: true
  mood: true
  key_backend: keyfinder       # keyfinder | essentia (keyfinder falls back to essentia)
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

`sync.extra_args` is the escape hatch: any sockseek option selecta doesn't
surface can be passed straight through — it is appended last, so it wins.

## `watchlist.yaml`

```yaml
entries:
  - source: https://open.spotify.com/playlist/...
    name: Inbox                # optional; shows up in the Grouping tag
    overrides:                 # per-source, merged over `sync`
      preferred_format: flac
```

Entries are watchable **feeds** — manage them with `selecta add <source>`:

- a Spotify playlist URL;
- `spotify:liked` / `spotify:top` — your Liked Songs / Top Tracks (needs the
  scopes from `selecta spotify-auth`, once);
- a local `.txt` list (one `Artist - Title` per line, `#` comments; stored as
  an absolute path). Missing lines are searched on Soulseek every run; deleted
  lines show up under "removed from playlist" in `status`.

For a one-off track, use `selecta enqueue "Artist - Title"` instead; it goes
into the queue, not the watchlist. Manual imports (`selecta import --playlist X`)
create playlists with source `manual:X` — same membership tracking, and the
name rides in the file's Comment tag (`From X`).

## `.env` (secrets only)

```
SLSK_USER=              SLSK_PASS=
SPOTIFY_CLIENT_ID=      SPOTIFY_CLIENT_SECRET=
SPOTIFY_REFRESH_TOKEN=  # from the one-time browser login (see README "Before you start")
```

Never put secrets in YAML, never pass them as CLI flags (shell history), never
commit `.env`. The `init` wizard writes it `0600`.


## Web UI

`selecta serve` starts a local server on `127.0.0.1:8765` (`--port` to change,
`--open` to launch a browser). It reads the same `settings.yaml` and
`pipeline.db` as the CLI, so the two are interchangeable — anything started in
the browser is visible to `selecta status` in a terminal, and the reverse.

Only one pipeline run happens at a time, across both front-ends. Whichever asks
second is refused with `a run is already in progress (pid N)` rather than
racing: two concurrent runs would mean two downloaders writing into one library
and two writers on one SQLite file. Read-only commands (`status`, `history`) and
watchlist edits are never blocked.

The printed URL carries a per-session token. Endpoints that change state require
it, because binding loopback alone would let any page open in the same browser
drive your pipeline unseen. The token lives in memory only — it is never written
to disk or to the log. Cross-origin requests are refused outright.

The browser cannot edit `settings.yaml`; config stays file-first.
