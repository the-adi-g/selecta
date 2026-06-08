# SPDX-License-Identifier: AGPL-3.0-or-later
"""Optional natural-language ingest layer over the queue (v0.2, PRD §15.5).

A thin LLM client that turns *messy* input ("that bicep tune from the boiler
room set") into a clean ``artist / title`` before enqueuing. It is **optional
and behind a feature flag**: the deterministic parser is always the fallback, so
the whole pipeline works with the agent disabled. The agent only ever calls the
selecta queue — the deterministic pipeline stays the source of truth.

**Provider-neutral.** The resolver speaks the OpenAI-compatible
``/chat/completions`` wire format over plain HTTP, so it works with any provider
or local runtime (OpenAI, OpenRouter, Groq, Together, Ollama, LM Studio, vLLM,
…) by pointing ``agent.base_url`` at it — no vendor SDK required. The resolver is
a protocol so it is also trivially mockable in tests.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.request import Request, urlopen

from selecta.db import Database, SourceChannel
from selecta.ingest import EnqueueResult, enqueue, parse_artist_title
from selecta.spotify import is_spotify_ref

if TYPE_CHECKING:
    from selecta.config import Settings

__all__ = [
    "OpenAICompatibleResolver",
    "ResolvedTrack",
    "Resolver",
    "build_resolver",
    "resolve_and_enqueue",
]


@dataclass(frozen=True)
class ResolvedTrack:
    artist: str | None
    title: str | None
    confidence: float = 0.0


@runtime_checkable
class Resolver(Protocol):
    def resolve(self, raw_text: str) -> ResolvedTrack | None: ...


_SYSTEM = (
    "You extract the artist and song title from a messy music request "
    "(slang, a description, or a forwarded message). "
    'Respond with ONLY a JSON object: {"artist": string|null, "title": string|null, '
    '"confidence": number between 0 and 1}. No prose, no code fences.'
)


class OpenAICompatibleResolver:
    """:class:`Resolver` for any OpenAI-compatible chat-completions endpoint."""

    def __init__(
        self, *, base_url: str, model: str, api_key: str | None = None, timeout: int = 30
    ) -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model = model
        self._api_key = api_key
        self._timeout = timeout

    def resolve(self, raw_text: str) -> ResolvedTrack | None:  # pragma: no cover - real network
        body = json.dumps(
            {
                "model": self._model,
                "temperature": 0,
                "max_tokens": 256,
                "messages": [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": raw_text},
                ],
            }
        ).encode()
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = Request(self._url, data=body, headers=headers)  # noqa: S310 - configured https
        with urlopen(request, timeout=self._timeout) as response:
            payload = json.loads(response.read())
        content = payload["choices"][0]["message"]["content"]
        return parse_resolution(content)


def parse_resolution(text: str) -> ResolvedTrack | None:
    """Parse the model's JSON reply; return ``None`` if unusable."""
    snippet = text.strip()
    start, end = snippet.find("{"), snippet.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data: dict[str, Any] = json.loads(snippet[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    title = data.get("title")
    if not title:
        return None
    return ResolvedTrack(
        artist=data.get("artist") or None,
        title=str(title),
        confidence=_coerce_confidence(data.get("confidence")),
    )


def _coerce_confidence(value: Any) -> float:
    """Coerce an untrusted ``confidence`` to a float; tolerate null/garbage.

    The model can return ``null``, a string, or a non-number; none of those must
    raise out of :func:`parse_resolution` (it would crash the Telegram loop).
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def build_resolver(settings: Settings, *, api_key: str | None = None) -> Resolver | None:
    """Return a resolver if the agent is enabled in config, else ``None``."""
    if not settings.agent.enabled:
        return None
    return OpenAICompatibleResolver(
        base_url=settings.agent.base_url, model=settings.agent.model, api_key=api_key
    )


def resolve_and_enqueue(
    db: Database,
    raw_text: str,
    *,
    resolver: Resolver | None = None,
    channel: SourceChannel | str = SourceChannel.CLI,
    playlist_id: int | None = None,
) -> tuple[EnqueueResult, ResolvedTrack | None]:
    """Enqueue ``raw_text``, using the resolver to clean up messy input first.

    The resolver is consulted only when the input is genuinely ambiguous (no
    ``artist - title`` separator and not a Spotify link) — links and well-formed
    requests stay on the fast deterministic path. Returns the enqueue result and
    the resolution (if one was produced).
    """
    artist, title = parse_artist_title(raw_text)
    resolved: ResolvedTrack | None = None
    spotify_uri = raw_text if is_spotify_ref(raw_text) else None

    if resolver is not None and artist is None and spotify_uri is None:
        resolved = resolver.resolve(raw_text)
        if resolved is not None and resolved.title:
            artist, title = resolved.artist, resolved.title

    result = enqueue(
        db,
        raw_text,
        channel=channel,
        playlist_id=playlist_id,
        resolved_artist=artist,
        resolved_title=title,
        spotify_uri=spotify_uri,
    )
    return result, resolved
