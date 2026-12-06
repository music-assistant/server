"""Tests for MSX Playlist mapping."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.msx_bridge.mappers import PlaylistTrack, map_tracks_to_msx_playlist
from music_assistant.providers.msx_bridge.provider import MSXBridgeProvider


def _mock_provider() -> MSXBridgeProvider:
    """Create a mock provider."""
    provider = MagicMock()
    provider.mass.metadata.get_image_url.return_value = "http://image.url"
    return provider


def _make_track(item_id: int, name: str, artist: str, duration: int) -> PlaylistTrack:
    """Create playlist rendering metadata."""
    return PlaylistTrack(
        name=name,
        uri=f"library://track/{item_id}",
        duration=duration,
        artist=artist,
        image=None,
    )


def test_map_tracks_to_msx_playlist_basic() -> None:
    """Test mapping tracks to MSX content page for playlist playback."""
    prov = _mock_provider()
    tracks = [
        _make_track(1, "Track 1", "Artist 1", 180),
        _make_track(2, "Track 2", "Artist 2", 200),
    ]

    content = map_tracks_to_msx_playlist(
        tracks=tracks,
        start_index=1,
        prefix="http://localhost",
        player_id="msx_1",
        provider=prov,
    )

    assert content.type == "list"
    # Always player:play — rotation puts the desired track at index 0
    assert content.action == "player:play"
    assert content.items is not None
    assert len(content.items) == 2

    # Items rotated by start_index=1: [Track 2, Track 1]
    item0 = content.items[0]
    assert item0.title == "Track 2"
    assert item0.action is not None
    assert item0.action.startswith("audio:")
    assert "library%3A%2F%2Ftrack%2F2" in item0.action
    assert "/msx/audio/msx_1?" in item0.action
    assert "&from_playlist=1" in item0.action
    assert item0.properties is not None
    assert item0.properties["button:next:action"] == "execute:http://localhost/api/next/msx_1"
    assert item0.properties["trigger:complete"].startswith(
        "execute:http://localhost/api/complete/msx_1?playback_id="
    )
    playback_id = item0.properties["trigger:complete"].split("playback_id=", 1)[1]
    assert "&playback_id=" + playback_id in item0.action
    assert item0.player_label == "Track 2"
    assert item0.duration == 200
    assert item0.label is not None
    assert "3:20" in item0.label
    assert "Artist 2" in item0.label

    item1 = content.items[1]
    assert item1.title == "Track 1"
    assert item1.action is not None
    assert "library%3A%2F%2Ftrack%2F1" in item1.action


def test_map_tracks_to_msx_playlist_start_zero() -> None:
    """Test that start_index=0 uses player:play action."""
    prov = _mock_provider()
    tracks = [_make_track(1, "Track 1", "Artist 1", 120)]

    content = map_tracks_to_msx_playlist(
        tracks=tracks,
        start_index=0,
        prefix="http://localhost",
        player_id="msx_1",
        provider=prov,
    )

    assert content.action == "player:play"


def test_map_tracks_to_msx_playlist_with_device_param() -> None:
    """Test that device_param is appended to audio URLs."""
    prov = _mock_provider()
    tracks = [_make_track(1, "Track 1", "Artist 1", 120)]

    content = map_tracks_to_msx_playlist(
        tracks=tracks,
        start_index=0,
        prefix="http://localhost",
        player_id="msx_1",
        provider=prov,
        device_param="device_id=my_tv",
    )

    assert content.items is not None
    assert content.items[0].action is not None
    assert "device_id=my_tv" in content.items[0].action


def test_map_tracks_to_msx_playlist_empty() -> None:
    """Test mapping empty track list."""
    prov = _mock_provider()
    content = map_tracks_to_msx_playlist(
        tracks=[],
        start_index=0,
        prefix="http://localhost",
        player_id="msx_1",
        provider=prov,
    )

    assert content.items is not None
    assert len(content.items) == 0


def test_map_tracks_to_msx_playlist_serialization() -> None:
    """Test that content serializes correctly with aliases."""
    prov = _mock_provider()
    tracks = [_make_track(1, "Track 1", "Artist 1", 180)]

    content = map_tracks_to_msx_playlist(
        tracks=tracks,
        start_index=0,
        prefix="http://localhost",
        player_id="msx_1",
        provider=prov,
    )

    data = content.model_dump(by_alias=True, exclude_none=True)
    assert data["type"] == "list"
    assert "template" in data
    assert len(data["items"]) == 1
    assert data["items"][0]["playerLabel"] == "Track 1"
    assert data["items"][0]["action"].startswith("audio:")


def test_known_duration_is_exposed_to_native_decoder() -> None:
    """Chunked audio still has a known duration in the native MSX controls."""
    content = map_tracks_to_msx_playlist(
        [_make_track(1, "Track", "Artist", 180)], 0, "http://ma", "msx_1", _mock_provider()
    )
    assert content.items is not None
    assert content.items[0].properties is not None
    assert content.items[0].properties["video:duration"] == "180"


@pytest.mark.parametrize(("stream_duration", "told"), [(40, "40"), (40.0, "40"), (40.6, "41")])
def test_served_duration_of_the_playing_track_is_told_in_whole_seconds(
    stream_duration: float, told: str
) -> None:
    """What is left of the playing track after a seek is told as the nearest second."""
    track = PlaylistTrack(
        name="Track",
        uri="library://track/1",
        duration=180,
        artist="Artist",
        image=None,
        queue_item_id="q1",
    )
    media = PlayerMedia(
        uri="library://track/1", duration=180, stream_duration=stream_duration, queue_item_id="q1"
    )

    content = map_tracks_to_msx_playlist(
        [track], 0, "http://ma", "msx_1", _mock_provider(), current_media=media
    )

    assert content.items is not None
    assert content.items[0].properties is not None
    assert content.items[0].properties["video:duration"] == told
