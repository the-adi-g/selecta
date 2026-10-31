# Troubleshooting

Start with `selecta doctor`: it lists anything missing and the exact fix.

## "Can't read Spotify: … run 'selecta spotify-auth'"

Playlist reads need a user login. Run `selecta spotify-auth` once; if the
browser says the redirect URI is invalid, the app's Redirect URI must be
exactly `http://127.0.0.1:48721/callback`. "Port 48721 is busy" means another
auth flow is still open — close it and retry.

## "Soulseek credentials missing"

Set `SLSK_USER` / `SLSK_PASS` in `.env`. Wanted tracks wait until then.

## Tracks listed under "Not found on Soulseek yet"

They are retried every run. The note says why:

- **no search results / no matching results** — nobody shares it, or not in
  FLAC/320 kbps within the length tolerance. Try `length_tolerance_s: 10`, or
  `extra_args: ["--fast-search"]`. The 320 kbps floor is deliberate and cannot
  be lowered.
- **only 256 kbps (need 320)** — the peer's MP3 was under the floor once
  measured; it was deleted and will be searched again.
- **sockseek exited N** — the run crashed; see the log with `--verbose`.

## "Soulseek kicked us: same account logged in elsewhere"

Another client (or a second selecta run) is using the same Soulseek account.
Only one may be logged in; use a dedicated account for selecta.

## "This database uses schema vN, written by an older selecta"

The ledger format changed and can't be upgraded in place. Move `pipeline.db`
aside (it lives in the data directory) and run again.

## "A pipeline run is already in progress"

Only one run — CLI or browser — may hold the pipeline lock at a time. Wait for
it, or if a crashed process left the lock behind, it is released when that
process is gone.

## A file named "… (2).flac"

A file selecta didn't download already had that name. selecta never overwrites
or moves files it doesn't own, so it stepped around it.

## Need a sockseek option selecta doesn't expose?

Put it in `sync.extra_args`; it is appended last to every invocation and wins.
