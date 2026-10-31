# Spotify

Spotify is selecta's source of truth for *what* a track is. It is read-only —
selecta never modifies your playlists — and it never asks for audio features
(Spotify deprecated `audio-features` / `audio-analysis` in Nov 2024).

## What selecta reads

| Call | Used for |
|---|---|
| playlist name + `playlist_items` | every watched playlist, on every sync |
| `track` | `selecta enqueue <spotify track url>` |
| `search` (type=track, top hit) | `selecta enqueue "artist - title"` |

From each track it keeps the Spotify id, ISRC, every credited artist, title,
album and duration. Those drive everything downstream:

- **dedup before download** — match on Spotify id, then ISRC (the same
  recording under another id, e.g. a single and its album cut), then the
  normalized primary artist + title;
- **the Soulseek search** — primary artist, title, album and length (sockseek
  rejects files more than `length_tolerance_s` off);
- **the file's tags** — artist, title, album, ISRC, and `SPOTIFY_TRACK_ID`.

Local files, podcast episodes and withdrawn tracks in a playlist are skipped:
there is nothing reliable to search for.

## Setting up the developer app

1. [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) →
   **Create app**, tick **Web API**.
2. Add the Redirect URI **exactly**: `http://127.0.0.1:48721/callback`.
3. Under **User Management**, add the Spotify account you'll log in with.
   (Spotify requires the app owner to have Premium.)
4. Put the Client ID/secret in `.env` (`selecta init` asks for them).
5. Run `selecta spotify-auth` once. It opens the browser, catches the callback
   on 127.0.0.1:48721, and saves `SPOTIFY_REFRESH_TOKEN` to `.env`. Scopes:
   `playlist-read-private`, `playlist-read-collaborative`.

Since 2025, dev-mode apps need a *user* token even for public playlists, so
syncing without the refresh token fails with a message pointing at
`spotify-auth`.

## When a read fails

A playlist that can't be read (outage, expired token, deleted upstream) is
skipped for that run with its memberships untouched — an error never looks like
every track being removed. Tracks already wanted still download. To retire a
playlist you deleted on Spotify, `selecta unwatch` it.
