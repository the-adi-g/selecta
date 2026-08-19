"""Spotify reading: payload shaping, scope errors, and the auth requirement.

Every network call is a seam the caller injects, so nothing here touches
accounts.spotify.com. These tests used to live in test_feeds.py, which reads
Spotify feeds but is not where selecta.spotify's own behavior belongs.
"""

from __future__ import annotations

import pytest

from selecta.config import Secrets
from selecta.spotify import (
    LIKED_SOURCE,
    TOP_SOURCE,
    SpotifyError,
    SpotifyTrack,
    _raise_for_scope,
    _track_from_payload,
    is_spotify_ref,
    is_spotify_url,
    read_liked_tracks,
    read_playlist_tracks,
    read_top_tracks,
)

# --------------------------------------------------------------------------- #
# Source detection
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("source", "is_url", "is_ref"),
    [
        ("https://open.spotify.com/playlist/abc", True, True),
        ("spotify:playlist:abc", True, True),
        ("https://open.spotify.com/track/abc", False, True),  # a ref, not a playlist
        ("spotify:track:abc", False, True),
        ("Bicep - Glue", False, False),
    ],
)
def test_source_detection(source: str, is_url: bool, is_ref: bool) -> None:
    assert is_spotify_url(source) is is_url
    assert is_spotify_ref(source) is is_ref


def test_pseudo_sources_are_refs_but_not_playlists() -> None:
    for source in (LIKED_SOURCE, TOP_SOURCE):
        assert is_spotify_ref(source)
        assert not is_spotify_url(source)


# --------------------------------------------------------------------------- #
# Payload shaping
# --------------------------------------------------------------------------- #


def test_track_from_payload_shapes() -> None:
    full = {
        "name": "Glue",
        "artists": [{"name": "Bicep"}],
        "uri": "spotify:track:1",
        "external_ids": {"isrc": "GBX1"},
    }
    assert _track_from_payload(full) == SpotifyTrack(
        artist="Bicep", title="Glue", uri="spotify:track:1", isrc="GBX1"
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"name": "No Artists", "artists": []},
        {"artists": [{"name": "Bicep"}]},  # no name
        {"name": "", "artists": [{"name": "Bicep"}]},
    ],
)
def test_track_from_payload_rejects_unusable_rows(payload: object) -> None:
    """A local-only or unavailable track has no usable identity — skip it."""
    assert _track_from_payload(payload) is None


def test_track_from_payload_tolerates_a_missing_isrc() -> None:
    parsed = _track_from_payload({"name": "Glue", "artists": [{"name": "Bicep"}]})
    assert parsed is not None and parsed.isrc is None and parsed.uri is None


# --------------------------------------------------------------------------- #
# Errors are actionable
# --------------------------------------------------------------------------- #


def test_raise_for_scope_maps_403_to_the_missing_scope() -> None:
    class Fake403(Exception):
        http_status = 403

    with pytest.raises(SpotifyError, match="user-library-read.*spotify-auth"):
        _raise_for_scope(Fake403("forbidden"), LIKED_SOURCE, "user-library-read")


def test_raise_for_scope_wraps_anything_else() -> None:
    with pytest.raises(SpotifyError, match="API error"):
        _raise_for_scope(RuntimeError("boom"), LIKED_SOURCE, "user-library-read")


@pytest.mark.parametrize("reader", [read_liked_tracks, read_top_tracks])
def test_user_feeds_require_a_refresh_token(reader: object) -> None:
    """Liked/Top have no app-only path, so the message must point at the fix."""
    with pytest.raises(SpotifyError, match="spotify-auth"):
        reader(LIKED_SOURCE, Secrets())  # type: ignore[operator]


def test_playlist_read_without_credentials_names_the_env_vars() -> None:
    with pytest.raises(SpotifyError, match="SPOTIFY_CLIENT_ID"):
        read_playlist_tracks("https://open.spotify.com/playlist/p", Secrets())
