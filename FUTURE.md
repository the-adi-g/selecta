# Future ideas

Features removed from or never built into selecta, kept here as a backlog.
For prior implementations, see git history (tag `v0.2.0` has the last version
of the removed v0.2 features).

- **Telegram listener** — `selecta listen`: a long-poll Telegram bot with a
  chat-ID allowlist that enqueued tracks sent to it on the go (removed in 0.3.0).
- **Beatgrid / cue generation** — precompute beatgrids and hot cues instead of
  letting rekordbox do it on import.
- **Transfer module** — sync the tagged library to the DJ machine (Syncthing /
  rsync) as a pipeline step.
- **Mixed In Key backend** — an alternative KeyProvider for people who own MIK.
- **Smart crates** — auto-generate playlists/crates from analysis (genre, mood,
  BPM range, Camelot-compatible sets).
- **M3U export** — write per-playlist .m3u files from the recorded
  playlist membership, next to the library.
- **Per-platform sockseek SHA-256 pinning** — `ensure_sldl` already accepts
  `expected_sha256`; record per-asset checksums at pin-bump time.
- **Spotify metadata enrichment** — the API still exposes per-track
  `duration_ms` (validate Soulseek candidates by length for `enqueue` queries),
  album `release_date` + `label` (year/label tags — label crates), and artist
  `genres` (blend with the Essentia genre when the model is unsure).