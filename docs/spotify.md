# Spotify: what selecta uses, and what's possible

This page covers three things: **what selecta does with Spotify today**, **how to
set up the developer app**, and **notes on going further** — using the API to keep
track of and reorganise your music and playlists.

## What selecta uses today (minimal, on purpose)

selecta touches exactly one Spotify endpoint: **`playlist_items`** — it reads the
*track listing* (artist, title, Spotify URI) of a playlist, with pagination.
That's it. See [`src/selecta/spotify.py`](../src/selecta/spotify.py).

- **Auth:** the app-only **Client Credentials** flow (no user login). This can
  read **public** playlists and catalog data, nothing user-private.
- **What it does with the listing:** feeds the tracks into the download queue,
  and records playlist → track membership in SQLite (`playlists` +
  `playlist_tracks`). On every `run`, watched playlists are re-polled, so tracks
  you *add* to a playlist get picked up automatically. This is the "keep track of
  a playlist over time" behaviour, already built.
- **What it deliberately does NOT use:** `audio-features` / `audio-analysis`.
  Spotify **deprecated** those (and `recommendations`, `related-artists`,
  featured/category playlists, and preview URLs) for new apps in **Nov 2024**.
  Every audio trait — BPM, key/Camelot, energy, genre, mood — is computed
  **locally** by Essentia/keyfinder instead. This is the key constraint below.

## Setting up the developer app (5 minutes)

1. Go to the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)
   and log in with your normal Spotify account.
2. **Create app** → give it any name/description. For the current read-only
   feature you don't need a redirect URI; for the OAuth features below, add a
   Redirect URI (e.g. `http://localhost:8888/callback`).
3. Copy the **Client ID** and **Client Secret**.
4. Put them where selecta reads secrets — either run `./setup.sh` (it prompts for
   them) or add to `.env`:
   ```
   SPOTIFY_CLIENT_ID=...
   SPOTIFY_CLIENT_SECRET=...
   ```
5. Install the extra if running natively: `pip install 'selecta[spotify]'`
   (already bundled in the Docker image).

That's all the current pipeline needs. The rest of this page is about *more*.

## The two auth modes (this decides what's possible)

| | Client Credentials (today) | Authorization Code / OAuth (to add) |
|---|---|---|
| User login? | No | Yes (one browser consent, token cached) |
| Public playlists / catalog / search | ✅ | ✅ |
| **Your private playlists** | ❌ | ✅ (`playlist-read-private`) |
| **Your Liked Songs / saved albums** | ❌ | ✅ (`user-library-read`) |
| **Top tracks/artists, recently played** | ❌ | ✅ (`user-top-read`, `user-read-recently-played`) |
| **Create / edit / reorder playlists** | ❌ | ✅ (`playlist-modify-public/-private`) |
| **Follow / unfollow** | ❌ | ✅ (`user-follow-modify`) |

So: **reading your whole library and *writing* playlists back needs the OAuth
flow.** selecta doesn't ship that yet — it's the main thing to add for the
"reorganise my music and playlists" goal.

## Keeping track of your stuff

Things that are practical to build on top of the API:

- **Snapshot your library** — periodically pull every playlist + Liked Songs into
  the local SQLite DB (playlists already have a table). Diff against last
  snapshot to see **what you added/removed**, when, and in which playlist.
- **"New since last run"** — the watchlist polling already detects additions to
  *watched public* playlists; with OAuth this extends to your private ones and
  Liked Songs, so anything you save on your phone flows into the download queue.
- **Cross-playlist dedupe report** — find tracks that appear in many playlists, or
  liked-but-not-in-any-playlist orphans.
- **Provenance** — every downloaded file already knows which playlist(s) it came
  from; that can ride into the file's Grouping tag for rekordbox crates.

## Reorganising music & playlists — what's possible

The powerful move is combining **Spotify's organisation** (your playlists, saves,
metadata) with **selecta's local analysis** (BPM, Camelot key, energy, genre,
mood) — precisely the audio traits Spotify no longer exposes.

Concrete ideas, and what each needs:

| Idea | Needs | Notes |
|---|---|---|
| **Harmonic / energy-sorted playlists** — reorder a playlist by Camelot wheel then energy for smoother sets | OAuth write + local analysis | Match Spotify URIs ↔ analyzed library, sort, `playlist_reorder`/rebuild |
| **Auto-crate by genre/mood** — split a big "liked" dump into House / Techno / DnB / Chill playlists | OAuth write + local analysis | Uses selecta's controlled vocab (see [analysis.md](analysis.md)) |
| **BPM-range playlists** — e.g. "124–128 warmup", "peak 130+" | OAuth write + local analysis | Trait comes from Essentia, not Spotify |
| **Dedupe & merge** — collapse duplicates across playlists, remove dead/relinked tracks | OAuth write | Metadata-only; no analysis needed |
| **Archive → download** — mirror a Spotify playlist into your owned, tagged library | Client Credentials (public) or OAuth (private) | This is the core selecta flow today |
| **Metadata tidy** — sort by artist/album/date-added/popularity, backfill genres from Spotify *artist* genres | OAuth (for private) | Artist genres are still available; track audio-features are not |
| **Rebalance by "freshness"** — surface saves you never play using recently-played/top data | OAuth (`user-top-read`, recently-played) | Read-only |

**Hard limits to know:** playlist edits need OAuth scopes; adds are 100 tracks per
request; a playlist maxes at ~10,000 tracks; the API is rate-limited (batch and
back off). And again — **no Spotify audio features**, so any "sort by energy/key"
must use selecta's local analysis (which is exactly why it exists).

## Want me to build any of this?

The natural next feature is an **OAuth mode** for selecta (`spotify login`,
cached token) plus a couple of commands on top of it — e.g.:

- `spotify pull` — snapshot your playlists + Liked Songs into the DB (tracking).
- `spotify crates` — generate genre/mood/BPM/harmonic playlists **back into
  Spotify** from the analyzed library.

These are additive and don't touch the download/analyze/tag core. Say the word
and I'll scope it as a proper phase. Until then, the read-only playlist ingestion
above works with just the Client ID/Secret.
