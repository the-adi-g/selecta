# SPDX-License-Identifier: AGPL-3.0-or-later
"""Library history: parse --since expressions and group events for display."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from selecta.db import Event

__all__ = ["SINCE_HELP", "describe_track", "group_events", "parse_since"]

_RELATIVE = re.compile(r"^(\d+)([hdw])$", re.IGNORECASE)
_UNIT = {"h": "hours", "d": "days", "w": "weeks"}

SINCE_HELP = "expected something like 7d, 24h, 2w, or a date (2026-08-01)"


def parse_since(text: str, *, now: datetime | None = None) -> datetime:
    """Turn ``7d`` / ``24h`` / ``2w`` / ``2026-08-01`` into an aware UTC datetime.

    Raises :class:`ValueError` (message includes the accepted formats) on
    anything else.
    """
    now = now or datetime.now(UTC)
    raw = text.strip()
    match = _RELATIVE.match(raw)
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        return now - timedelta(**{_UNIT[unit]: amount})
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"can't parse --since {text!r}: {SINCE_HELP}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def group_events(events: list[Event]) -> dict[str, list[Event]]:
    """Bucket events by kind, preserving order. Only non-empty kinds appear."""
    grouped: dict[str, list[Event]] = {}
    for event in events:
        grouped.setdefault(event.kind, []).append(event)
    return grouped


def describe_track(event: Event) -> str:
    """``Artist - Title`` with graceful fallbacks for missing metadata."""
    if event.artist and event.title:
        return f"{event.artist} - {event.title}"
    return event.title or event.artist or f"track #{event.track_id or '?'}"
