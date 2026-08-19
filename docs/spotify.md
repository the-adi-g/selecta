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

So: **reading your whole library needs the OAuth flow — and selecta ships it**:
run `selecta spotify-auth` once. It opens the browser, uses the same
`http://127.0.0.1:48721/callback` redirect the app already whitelists, asks for
`playlist-read-private`, `playlist-read-collaborative`, `user-library-read`,
and `user-top-read`, and saves the refresh token into `.env`. After that,
`selecta add spotify:liked` and `selecta add spotify:top` behave exactly like
watched playlists. (Tokens minted by sockseek's own login lack the library
scopes — if a poll 403s, re-run `selecta spotify-auth`.) Playlist *writing*
scopes are still not requested — selecta never modifies your Spotify data.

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

## Going further

Ideas that build on this — OAuth login, private playlists / Liked Songs
ingestion, library snapshot & diff, and writing analysis-driven playlists back
to Spotify — live in [FUTURE.md](../FUTURE.md).
