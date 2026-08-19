# SPDX-License-Identifier: AGPL-3.0-or-later
"""Neutral string helpers shared by the modules that name tracks.

Extracted so ``feeds`` need not import ``queue``: feeds parses the lines of a
local list, queue parses a CLI request, and both wanted the same function —
which made feeds -> queue -> sync -> feeds a cycle that every call site had to
work around with a function-local import.
"""

from __future__ import annotations

__all__ = ["parse_artist_title"]

# Hyphen plus the en and em dashes, which Spotify and hand-written lists both use.
_SEPARATORS = (" - ", " \u2013 ", " \u2014 ")


def parse_artist_title(raw: str) -> tuple[str | None, str | None]:
    """Split an ``artist - title`` string; otherwise treat the whole as a title."""
    text = raw.strip()
    for separator in _SEPARATORS:
        if separator in text:
            artist, _, title = text.partition(separator)
            return artist.strip() or None, title.strip() or None
    return None, text or None
