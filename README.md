# selecta

A command-line tool that automates a DJ's music-collection pipeline:

> Spotify playlists / loose queries → **Soulseek download** (via the external `sldl`)
> → **deduplicated local library** → **Essentia + keyfinder-cli analysis**
> (BPM, key/Camelot, energy, genre, mood) → **tags written into the files** that
> rekordbox reads → *(manual)* rekordbox import.

State lives in a local SQLite database. Configuration is layered
(defaults → YAML → secrets → passthrough). Linux-first; macOS supported.

**Status: WIP.** See [`PRD.md`](PRD.md) for the full specification and the phased
build plan, and [`CLAUDE.md`](CLAUDE.md) for the working rules.

## License

Licensed under **AGPL-3.0-or-later** — Essentia is imported as a library, so its
copyleft reaches this code. Full text in [`LICENSE`](LICENSE).

### License header convention

Source files do not each carry a full license block. The repository-level
[`LICENSE`](LICENSE) governs all files, and `pyproject.toml` declares the SPDX
expression `AGPL-3.0-or-later`. New non-trivial modules may carry a single SPDX
line at the top:

```python
# SPDX-License-Identifier: AGPL-3.0-or-later
```

Third-party tooling and its licenses are tracked in `THIRD_PARTY.md` (Phase 10).
