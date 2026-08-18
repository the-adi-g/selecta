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
