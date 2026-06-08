"""Phase 14: optional LLM agent — resolution parsing + resolve-and-enqueue.

The LLM is mocked via a stub Resolver. No network, no provider, no key.
"""

from __future__ import annotations

import pytest

from selecta.agent import (
    ResolvedTrack,
    build_resolver,
    parse_resolution,
    resolve_and_enqueue,
)
from selecta.config import Settings
from selecta.db import Database, QueueStatus, SourceChannel


class _StubResolver:
    def __init__(self, result: ResolvedTrack | None) -> None:
        self.result = result
        self.calls: list[str] = []

    def resolve(self, raw_text: str) -> ResolvedTrack | None:
        self.calls.append(raw_text)
        return self.result


# --------------------------------------------------------------------------- #
# parse_resolution
# --------------------------------------------------------------------------- #


def test_parse_resolution_plain_json() -> None:
    got = parse_resolution('{"artist": "Bicep", "title": "Glue", "confidence": 0.9}')
    assert got == ResolvedTrack(artist="Bicep", title="Glue", confidence=0.9)


def test_parse_resolution_tolerates_surrounding_text() -> None:
    got = parse_resolution('Sure!\n{"artist": "Four Tet", "title": "Baby"}\nHope that helps')
    assert got is not None and got.artist == "Four Tet"


def test_parse_resolution_rejects_no_title() -> None:
    assert parse_resolution('{"artist": "X", "title": null}') is None
    assert parse_resolution("not json") is None


@pytest.mark.parametrize("conf", ["null", '"high"', "[]", '"0.8"'])
def test_parse_resolution_tolerates_bad_confidence(conf: str) -> None:
    # Untrusted model output must never raise out of the parser (it would crash
    # the Telegram long-poll loop). "0.8" (numeric string) still coerces.
    got = parse_resolution(f'{{"title": "Baby", "confidence": {conf}}}')
    assert got is not None and got.title == "Baby"
    assert got.confidence == (0.8 if conf == '"0.8"' else 0.0)


# --------------------------------------------------------------------------- #
# build_resolver (feature flag)
# --------------------------------------------------------------------------- #


def test_build_resolver_disabled_by_default() -> None:
    settings = Settings.model_validate({"library": {"path": "/m"}})
    assert build_resolver(settings) is None


def test_build_resolver_enabled() -> None:
    settings = Settings.model_validate(
        {"library": {"path": "/m"}, "agent": {"enabled": True, "base_url": "http://x/v1"}}
    )
    resolver = build_resolver(settings, api_key="k")
    assert resolver is not None


# --------------------------------------------------------------------------- #
# resolve_and_enqueue
# --------------------------------------------------------------------------- #


def test_resolver_used_for_messy_input() -> None:
    db = Database.open(":memory:")
    resolver = _StubResolver(ResolvedTrack(artist="Bicep", title="Glue", confidence=0.9))
    result, resolved = resolve_and_enqueue(
        db, "that bicep glue tune", resolver=resolver, channel=SourceChannel.TELEGRAM
    )
    assert resolver.calls == ["that bicep glue tune"]  # consulted
    assert result.outcome == "queued"
    assert resolved is not None and resolved.artist == "Bicep"
    item = db.queue_by_status(QueueStatus.PENDING)[0]
    assert item.resolved_artist == "Bicep" and item.resolved_title == "Glue"


def test_resolver_skipped_for_clean_artist_title() -> None:
    db = Database.open(":memory:")
    resolver = _StubResolver(ResolvedTrack(artist="Wrong", title="Wrong"))
    resolve_and_enqueue(db, "Four Tet - Baby", resolver=resolver)
    assert resolver.calls == []  # clean input -> deterministic path, no LLM call
    item = db.queue_by_status(QueueStatus.PENDING)[0]
    assert item.resolved_artist == "Four Tet"


def test_resolver_skipped_for_spotify_link() -> None:
    db = Database.open(":memory:")
    resolver = _StubResolver(ResolvedTrack(artist="X", title="Y"))
    resolve_and_enqueue(db, "https://open.spotify.com/track/abc", resolver=resolver)
    assert resolver.calls == []
    item = db.queue_by_status(QueueStatus.PENDING)[0]
    assert item.spotify_uri == "https://open.spotify.com/track/abc"


def test_no_resolver_falls_back_to_deterministic() -> None:
    db = Database.open(":memory:")
    result, resolved = resolve_and_enqueue(db, "some obscure track", resolver=None)
    assert resolved is None and result.outcome == "queued"


def test_resolver_returning_none_falls_back() -> None:
    db = Database.open(":memory:")
    resolver = _StubResolver(None)  # LLM couldn't resolve
    result, resolved = resolve_and_enqueue(db, "???", resolver=resolver)
    assert resolved is None and result.outcome == "queued"  # still enqueued deterministically
