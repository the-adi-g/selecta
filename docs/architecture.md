# Architecture

```
Spotify playlists / loose queries
        │
        ▼
   [ sync ]  ── wraps external sldl ── downloads from Soulseek
        │            (state: sldl _index.csv + our SQLite)
        ▼
  [ library ]  ── ingest, content-hash, dedup (prefer lossless), optional wav→flac
        │
        ▼
  [ analyze ]  ── Essentia (BPM, genre, mood, danceability, energy)
        │          + keyfinder-cli (key → Camelot)   [pluggable backends]
        │          results cached in SQLite, keyed by content hash
        ▼
   [ tag ]   ── mutagen writes BPM / key / energy / genre / mood into files
        │
        ▼
  tagged library on disk  ──►  (manual)  rekordbox import + "reload tags"
```

## Modules (`src/selecta/`)

| Module | Responsibility |
|---|---|
| `__init__.py` | `APP_NAME` / version — the single source of truth for the project name (PRD §5.4). Everything at runtime derives from it. |
| `config.py` | Layered settings + watchlist (pydantic), `Secrets` from `.env`, and `AppPaths` (all dirs derive from `APP_NAME`). |
| `db.py` | SQLite schema, append-only migrations, and a typed DAL. Content-hash-keyed for idempotency. |
| `hashing.py` | SHA-256 content hashing shared by sync + library. |
| `sync.py` | sldl wrapper: pinned-binary auto-download, invocation rendering (creds in env, never argv), `_index.csv` parsing. |
| `library.py` | Ingest, normalization, prefer-lossless dedup, WAV→FLAC transcode. |
| `analyze/` | `Analyzer` protocol + composition; `essentia_backend`, `keyfinder_backend`; Camelot + energy helpers. |
| `models_cache.py` | Fetch + checksum + cache Essentia models. |
| `tag.py` | Format-aware mutagen writers mapped to rekordbox fields; controlled vocabulary. |
| `doctor.py` | Environment diagnostics. |
| `wizard.py` | Interactive `init`. |
| `cli.py` | Typer wiring over all of the above. |

## Key design properties

- **Idempotency** — tracks are keyed by content hash; every command skips
  already-done work, so re-running `run` does nothing if nothing changed.
- **Pluggable analysis** — the orchestrator depends on protocols, not Essentia.
  Backends register by name in config (`analysis.key_backend`).
- **No imported copyleft CLIs** — `sldl` and `keyfinder-cli` are subprocesses.
- **No name literals** — the project name lives only in `pyproject.toml` and the
  package directory; runtime uses derive from `APP_NAME`.

## Configuration layering (highest precedence wins)

```
explicit overrides  >  SELECTA_* env vars  >  settings.yaml  >  baked-in defaults
```

Credentials are separate: `.env` / keyring → `Secrets`, never in YAML.
`sync.extra_args` is a raw passthrough appended last to the sldl invocation.
