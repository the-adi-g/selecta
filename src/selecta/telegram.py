# SPDX-License-Identifier: AGPL-3.0-or-later
"""Telegram long-poll listener for on-the-go ingestion (v0.2, PRD §15.1B/§15.4).

A long-running listener uses Telegram's ``getUpdates`` **long-poll** — purely
**outbound**, so a home-NAT machine never needs an inbound port (§15 hard
constraint). Each message (a link, a forwarded share, or freeform
``artist - title``) is enqueued deterministically and acknowledged with a status
reply. A **chat-ID allowlist** ensures the bot only answers its owner.

The Telegram API is modeled as an injectable :class:`TelegramClient` so the
listener is fully testable offline; :class:`HttpTelegramClient` is the real
implementation. No LLM is involved here — that is the optional Phase 14 layer.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode
from urllib.request import urlopen

from selecta.agent import Resolver, resolve_and_enqueue
from selecta.db import Database, SourceChannel

__all__ = [
    "HttpTelegramClient",
    "TelegramClient",
    "TelegramMessage",
    "handle_message",
    "parse_allowlist",
    "run_listener",
]


@dataclass(frozen=True)
class TelegramMessage:
    update_id: int
    chat_id: int
    text: str | None


class TelegramClient(Protocol):
    def get_updates(self, *, offset: int | None, timeout: int) -> list[TelegramMessage]: ...

    def send_message(self, chat_id: int, text: str) -> None: ...


def parse_allowlist(raw: str | None) -> set[int]:
    """Parse the comma-separated ``TELEGRAM_ALLOWED_CHAT_IDS`` into a set of ints."""
    if not raw:
        return set()
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part:
            try:
                out.add(int(part))
            except ValueError:
                continue
    return out


def handle_message(
    db: Database, message: TelegramMessage, *, resolver: Resolver | None = None
) -> str | None:
    """Process one allowlisted message; return the reply text (or ``None``).

    The chat-ID allowlist is enforced by :func:`run_listener` before this is
    called. An empty/non-text message gets a usage hint. When a ``resolver`` is
    given (the optional agent), messy input is cleaned up before enqueuing.
    """
    text = (message.text or "").strip()
    if not text:
        return "Send me a Spotify link or 'artist - title' and I'll queue it. 🎶"
    if text.startswith("/"):
        return _handle_command(text)

    result, resolved = resolve_and_enqueue(
        db, text, resolver=resolver, channel=SourceChannel.TELEGRAM
    )
    if result.outcome == "duplicate":
        return f"✅ Already in your library: {text}"
    if resolved is not None and resolved.title:
        who = f"{resolved.artist} - {resolved.title}" if resolved.artist else resolved.title
        return f"🔎 Queued (read as: {who}) — I'll grab it on the next run."
    return f"🔎 Queued: {text} — I'll grab it on the next run."


def _handle_command(text: str) -> str:
    command = text.split()[0].lower()
    if command in ("/start", "/help"):
        return (
            "I queue tracks for your DJ library. Send me:\n"
            "• a Spotify playlist/track link\n"
            "• 'artist - title'\n"
            "• or a forwarded message with either.\n"
            "They download on the next scheduled run."
        )
    return "Unknown command. Send a link or 'artist - title'."


def run_listener(
    db: Database,
    client: TelegramClient,
    *,
    allowed_chats: set[int],
    resolver: Resolver | None = None,
    long_poll_timeout: int = 30,
    should_stop: Callable[[], bool] = lambda: False,
) -> None:
    """Long-poll for updates and reply to allowlisted chats until ``should_stop``.

    Non-allowlisted chats are silently ignored (the bot reveals nothing to
    strangers). The update offset advances past every message — including
    ignored ones — so they aren't reprocessed.
    """
    offset: int | None = None
    while not should_stop():
        updates = client.get_updates(offset=offset, timeout=long_poll_timeout)
        for message in updates:
            offset = message.update_id + 1
            # Deny-all on an empty allowlist (never allow-all): only explicitly
            # listed chats are served.
            if message.chat_id not in allowed_chats:
                continue
            reply = handle_message(db, message, resolver=resolver)
            if reply is not None:
                client.send_message(message.chat_id, reply)


class HttpTelegramClient:  # pragma: no cover - real network path
    """Telegram Bot API client over HTTPS long-poll (outbound only)."""

    def __init__(self, token: str) -> None:
        self._base = f"https://api.telegram.org/bot{token}"

    def get_updates(self, *, offset: int | None, timeout: int) -> list[TelegramMessage]:
        params: dict[str, str] = {"timeout": str(timeout)}
        if offset is not None:
            params["offset"] = str(offset)
        url = f"{self._base}/getUpdates?{urlencode(params)}"
        with urlopen(url, timeout=timeout + 10) as response:  # noqa: S310 - pinned https api
            payload = json.loads(response.read())
        messages: list[TelegramMessage] = []
        for update in payload.get("result", []):
            msg = update.get("message") or update.get("channel_post") or {}
            chat = msg.get("chat") or {}
            if "id" not in chat:
                continue
            messages.append(
                TelegramMessage(
                    update_id=update["update_id"], chat_id=chat["id"], text=msg.get("text")
                )
            )
        return messages

    def send_message(self, chat_id: int, text: str) -> None:
        data = urlencode({"chat_id": str(chat_id), "text": text}).encode()
        with urlopen(f"{self._base}/sendMessage", data=data, timeout=30):  # noqa: S310
            pass
