"""Spotify reading: link detection, payload shaping, and the credential gate.

Nothing here touches the network: the live client is only built behind
``connect``, whose refusals are what is tested.
"""

from __future__ import annotations

import pytest

from selecta.config import Secrets
from selecta.spotify import SpotifyError, connect, is_playlist_ref, is_track_ref, parse_track


@pytest.mark.parametrize(
    ("source", "playlist", "track"),
    [
        ("https://open.spotify.com/playlist/37i9dQZF1DX", True, False),
        ("https://open.spotify.com/intl-de/playlist/abc?si=x", True, False),
        ("spotify:playlist:abc", True, False),
        ("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC", False, True),
        ("spotify:track:abc", False, True),
        ("https://open.spotify.com/album/abc", False, False),
        ("Bicep - Glue", False, False),
    ],
)
def test_link_detection(source: str, playlist: bool, track: bool) -> None:
    assert is_playlist_ref(source) is playlist
    assert is_track_ref(source) is track


def _payload(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "4uLU6h",
        "type": "track",
        "name": "Glue",
        "artists": [{"name": "Bicep"}, {"name": "Hammer"}],
        "album": {"name": "Bicep"},
        "duration_ms": 269_000,
        "external_ids": {"isrc": "gb-cfp-17-00107"},
    }
    base.update(over)
    return base


def test_parse_track_keeps_everything_dedup_and_tagging_need() -> None:
    track = parse_track(_payload())
    assert track is not None
    assert track.spotify_id == "4uLU6h"
    assert track.artists == ("Bicep", "Hammer")
    assert track.artist == "Bicep" and track.artists_display == "Bicep, Hammer"
    assert (track.title, track.album, track.duration_ms) == ("Glue", "Bicep", 269_000)
    assert track.isrc == "GBCFP1700107"  # normalized: upper-case, no dashes


@pytest.mark.parametrize(
    "payload",
    [
        None,
        _payload(is_local=True),  # a local file in the playlist: nothing to search for
        _payload(type="episode"),
        _payload(id=None),  # withdrawn from Spotify
        _payload(name=""),
        _payload(artists=[]),
    ],
)
def test_parse_track_skips_what_cannot_be_downloaded(payload: object) -> None:
    assert parse_track(payload) is None


def test_parse_track_tolerates_missing_optional_fields() -> None:
    track = parse_track(_payload(album=None, duration_ms=0, external_ids=None))
    assert track is not None
    assert track.album is None and track.duration_ms is None and track.isrc is None


def test_connect_needs_app_credentials() -> None:
    with pytest.raises(SpotifyError, match="SPOTIFY_CLIENT_ID"):
        connect(Secrets())


def test_connect_needs_the_user_login() -> None:
    with pytest.raises(SpotifyError, match="spotify-auth"):
        connect(Secrets(spotify_client_id="id", spotify_client_secret="secret"))
