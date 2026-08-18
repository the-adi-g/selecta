# On-the-go ingestion (v0.2)

Keep the crate filling without manual work: two **pull-based**, outbound-only
channels feed one shared **queue**, with global deduplication. No inbound ports,
no public endpoint (PRD §15 hard constraint).

## The queue

Every on-the-go request becomes a `queue` row:
`pending → resolving → enqueued → downloading → done | failed | duplicate`.
`run` drains pending items: search via sldl → ingest → update status.

```
selecta enqueue "Bicep - Glue"            # add one request
selecta enqueue "https://open.spotify.com/track/..."
selecta status                            # shows queue counts
selecta run                               # polls playlists, drains the queue, then analyze+tag
```

### Pre-search dedup (the third dedup point)

Before spending a Soulseek search, a candidate's normalized `artist + title` is
matched against existing tracks **and** active queue rows. A hit skips the
search and just records playlist membership. Combined with content-hash and
prefer-lossless dedup, a track in N playlists/channels is one file with N
membership rows.

## Channel A — watched Spotify playlists

Every Spotify playlist in `watchlist.yaml` is polled on each `run`; new tracks
are enqueued, dups add membership. Needs `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`
in `.env` and the `selecta[spotify]` extra. Spotify is read for **listings only**.
