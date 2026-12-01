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

- **Transfer module** — sync the tagged library to the DJ machine (Syncthing /
  rsync) as a pipeline step.
- **M3U export** — write per-playlist .m3u files from the recorded
  playlist membership, next to the library.
- **Per-platform sockseek SHA-256 pinning** — `ensure_sldl` already accepts
  `expected_sha256`; record per-asset checksums at pin-bump time.
- **Spotify metadata enrichment** — album `release_date` + `label` and artist
  `genres` could ride into the year/label/genre tags.
- **Move library folder** — let Settings move an existing library to a new
  folder instead of showing it read-only once the ledger holds files. It must
  move only ledger-owned files (golden rule 7: anything else in the folder
  stays put), update every ledger path in the same transaction, survive being
  interrupted halfway (resume or roll back on the next run), and refuse a
  target inside the old folder or one that already holds same-named files.
- **Removed in 0.4.0, when selecta became a Spotify downloader** (all in git
  history before that release):
  - **Audio analysis** — BPM, key → Camelot (Essentia + keyfinder-cli) and
    genre, plus the rekordbox tag writer (Camelot in KEY, playlists in Comments).
  - **Importing your own files** — `selecta import`, the watched inbox folder,
    and `selecta scan` adopting untracked library files.
  - **WAV/AIFF → FLAC transcoding** — moot now that only FLAC/MP3 are accepted.
  - **Liked Songs / Top Tracks / local `.txt` list feeds.**