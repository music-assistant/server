"""Tests for the album the Spotify provider takes from a Spotify track."""

from typing import Any
from unittest.mock import MagicMock

from music_assistant.providers.spotify.parsers import parse_track
from music_assistant.providers.spotify.provider import SpotifyProvider

_PLACEHOLDER_ALBUM: dict[str, Any] = {
    "type": "album",
    "album_type": "album",
    "href": "https://api.spotify.com/v1/albums/null",
    "id": None,
    "images": [],
    "name": None,
    "release_date": "0000",
    "release_date_precision": "year",
    "uri": None,
    "artists": None,
    "external_urls": {"spotify": "https://open.spotify.com/album/null"},
    "total_tracks": None,
}

_ALBUM: dict[str, Any] = {
    "album_type": "album",
    "id": "album1",
    "name": "Album 1",
    "images": [{"url": "https://example.com/cover.jpg", "height": 640, "width": 640}],
    "release_date": "2020-05-01",
    "artists": [
        {
            "id": "artist1",
            "name": "Artist 1",
            "external_urls": {"spotify": "https://open.spotify.com/artist/artist1"},
        }
    ],
    "external_urls": {"spotify": "https://open.spotify.com/album/album1"},
}


def _make_provider() -> SpotifyProvider:
    """Return a Spotify provider that needs no Spotify account."""
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.manifest = MagicMock(domain="spotify")
    return provider


def _track(album: dict[str, Any]) -> dict[str, Any]:
    """Return a track with the given album as the Spotify API gives it."""
    return {
        "id": "track1",
        "name": "Track 1",
        "duration_ms": 180000,
        "external_urls": {"spotify": "https://open.spotify.com/track/track1"},
        "external_ids": {"isrc": "USRC17607839"},
        "is_local": False,
        "is_playable": True,
        "explicit": False,
        "artists": [
            {
                "id": "artist1",
                "name": "Artist 1",
                "external_urls": {"spotify": "https://open.spotify.com/artist/artist1"},
            }
        ],
        "album": album,
    }


def test_track_with_placeholder_album_has_no_album() -> None:
    """A track whose album is a placeholder is kept, without an album."""
    track = parse_track(_track(_PLACEHOLDER_ALBUM), _make_provider())

    assert track.item_id == "track1"
    assert track.name == "Track 1"
    assert [artist.name for artist in track.artists] == ["Artist 1"]
    assert track.album is None
    assert not track.metadata.images


def test_track_with_album_has_its_album() -> None:
    """A track with a real album gets that album and its artwork."""
    track = parse_track(_track(_ALBUM), _make_provider())

    assert track.album is not None
    assert track.album.item_id == "album1"
    assert track.metadata.images
