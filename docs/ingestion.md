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

## Channel B — Telegram bot

A long-running listener (`selecta listen`) uses Telegram's `getUpdates`
long-poll — **outbound only, no inbound ports**. Send it a Spotify link, an
`artist - title`, or a forwarded share; it enqueues and replies with status.

- Set `TELEGRAM_BOT_TOKEN` (from @BotFather) and `TELEGRAM_ALLOWED_CHAT_IDS`
  (a comma-separated **allowlist** — the bot ignores everyone else) in `.env`.
- Run it as its own service: [`deploy/selecta-listen.service`](../deploy/selecta-listen.service).

## Optional LLM agent (any provider)

When `agent.enabled: true`, messy/ambiguous requests ("that bicep tune from the
boiler room set") are resolved to `artist / title` by an LLM before queuing. It's
**provider-neutral** — it speaks the OpenAI-compatible `/chat/completions` format,
so point `agent.base_url` at any provider or local runtime:

| Provider | `base_url` |
|---|---|
| OpenAI | `https://api.openai.com/v1` |
| OpenRouter | `https://openrouter.ai/api/v1` |
| Groq | `https://api.groq.com/openai/v1` |
| Ollama (local) | `http://localhost:11434/v1` (no key needed) |
| LM Studio (local) | `http://localhost:1234/v1` |

```yaml
agent:
  enabled: true
  base_url: http://localhost:11434/v1
  model: llama3.1
```

Set `LLM_API_KEY` in `.env` if your provider needs one (leave blank for local
runtimes). The agent is **optional**: links and `artist - title` always parse
deterministically, so everything works with it off — it only adds fuzzy
resolution for genuinely ambiguous input.
