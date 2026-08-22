# Future ideas

Features removed from or never built into selecta, kept here as a backlog.
For prior implementations, see git history (tag `v0.2.0` has the last version
of the removed v0.2 features).

- **Telegram listener** — `selecta listen`: a long-poll Telegram bot with a
  chat-ID allowlist that enqueued tracks sent to it on the go (removed in 0.3.0).
- **Energy and mood, done properly** — both were removed in 0.4.0 because the
  models were degenerate on a real library: energy only ever produced 3 or 4
  stars out of 5, and mood answered `sad` for 186 of 188 tracks, so Rating and
  Grouping sorted nothing while costing nine model downloads and most of the
  per-track inference. Worth revisiting with a calibrated scale (percentile-rank
  the raw emoMusic arousal across the library rather than binning it absolutely)
  and a mood model whose output actually varies. Until then, writing nothing
  beats writing noise. The schema columns were dropped in migration `_m0008`;
  the removed code is in git history before that commit.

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