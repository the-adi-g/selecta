# Future ideas

Features removed from or never built into selecta, kept here as a backlog.
For prior implementations, see git history (tag `v0.2.0` has the last version
of the removed v0.2 features).

- **LLM agent** — an optional, provider-neutral (OpenAI-compatible) resolver
  that turned messy requests ("that bicep tune from the boiler room set") into
  `artist - title` before queuing; could grow desperate-mode retries and
  Soulseek candidate selection via `sldl --print` (removed in 0.3.0).
- **Telegram listener** — `selecta listen`: a long-poll Telegram bot with a
  chat-ID allowlist that enqueued tracks sent to it on the go (removed in 0.3.0).
- **Beatgrid / cue generation** — precompute beatgrids and hot cues instead of
  letting rekordbox do it on import.
- **rekordbox.xml export** — write a collection XML so playlists/crates import
  in one step instead of tag-reload.
- **Transfer module** — sync the tagged library to the DJ machine (Syncthing /
  rsync) as a pipeline step.
- **Mixed In Key backend** — an alternative KeyProvider for people who own MIK.
- **Smart crates** — auto-generate playlists/crates from analysis (genre, mood,
  BPM range, Camelot-compatible sets).
- **M3U export** — write per-playlist .m3u files from the recorded
  playlist membership, next to the library.
- **Per-platform sockseek SHA-256 pinning** — `ensure_sldl` already accepts
  `expected_sha256`; record per-asset checksums at pin-bump time.
- **Spotify OAuth tooling** — user-login mode enabling: private playlists +
  Liked Songs ingestion, library snapshot/diff ("what did I add this week?"),
  cross-playlist dedupe reports, and writing analysis-driven playlists back to
  Spotify (harmonic/energy-sorted sets, genre/mood auto-crates, BPM-range
  playlists). Spotify has no audio features anymore, so selecta's local
  analysis is the differentiator here.
- **Spotify metadata enrichment** — the API still exposes per-track
  `duration_ms` (validate Soulseek candidates by length for `enqueue` queries),
  album `release_date` + `label` (year/label tags — label crates), and artist
  `genres` (blend with the Essentia genre when the model is unsure).
- **Liked Songs / top tracks / recently played ingestion** — user-library
  scopes; sockseek already supports `spotify-likes` as an input type.
- **Auto hot cues** — compute cue candidates from analysis (first beat after
  intro, first drop via the energy/loudness curve, outro start) and deliver
  A/B/C hot cues through the rekordbox.xml export; manual cues added in
  rekordbox stay untouched.
- **Loudness tags (ReplayGain/R128)** — non-destructive loudness values for
  players outside rekordbox (rekordbox itself uses its own Auto Gain and
  ignores ReplayGain).
