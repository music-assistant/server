"""Tests for how a Cast player is handed FLAC: as an HLS stream."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.player import PlayerMedia
from pychromecast.const import CAST_TYPE_AUDIO, CAST_TYPE_GROUP

from music_assistant.models.player_protocol import Delivery
from music_assistant.providers.chromecast.helpers import ChromecastInfo
from music_assistant.providers.chromecast.player import ChromecastPlayer
from tests.common import mock_player_mass

_BASE_URL = "http://192.168.1.124:8097"
_HLS_CONTENT_TYPE = "application/vnd.apple.mpegurl"


@pytest.mark.parametrize(
    ("model_name", "cast_type", "manufacturer"),
    [
        ("Google Nest Mini", CAST_TYPE_AUDIO, "Google Inc."),
        ("LS60D", CAST_TYPE_AUDIO, "Samsung"),
        ("Google Cast Group", CAST_TYPE_GROUP, "Google Inc."),
    ],
    ids=["google-device", "other-brand", "group"],
)
def test_flac_goes_out_as_hls_only(model_name: str, cast_type: str, manufacturer: str) -> None:
    """Every Cast player gets FLAC only as an HLS stream, WAV and MP3 as files or streams."""
    player = _player(model_name, cast_type, manufacturer)

    assert player.deliveries_for(ContentType.FLAC) == (Delivery.HLS,)
    assert player.deliveries_for(ContentType.WAV) == (Delivery.FILE, Delivery.STREAM)
    assert player.deliveries_for(ContentType.MP3) == (Delivery.FILE, Delivery.STREAM)


@pytest.mark.parametrize(
    ("media_type", "duration", "stream_path", "stream_type", "told_duration"),
    [
        (MediaType.TRACK, 198, "single", "BUFFERED", 198),
        (MediaType.TRACK, 198, "flow", "BUFFERED", None),
        (MediaType.RADIO, None, "single", "LIVE", None),
        (MediaType.AUDIO_SOURCE, None, "source", "LIVE", None),
    ],
    ids=["track", "flow", "radio", "live_source"],
)
def test_an_hls_stream_is_loaded_as_hls(
    media_type: MediaType,
    duration: int | None,
    stream_path: str,
    stream_type: str,
    told_duration: int | None,
) -> None:
    """The playlist of an HLS stream is loaded as HLS of fragmented MP4, as live as its media."""
    media = PlayerMedia(uri="library://item/1", media_type=media_type, duration=duration)

    item = _media_item(media, f"{_BASE_URL}/{stream_path}/s1/q1/q2/p1.flac/index.m3u8")

    assert item["contentType"] == _HLS_CONTENT_TYPE
    assert item["hlsSegmentFormat"] == "fmp4"
    assert item["streamType"] == stream_type
    assert item["duration"] == told_duration


def test_a_track_in_a_flow_stream_as_hls_tells_where_it_starts() -> None:
    """The Music Assistant app shows the progress of a track in a flow stream that is HLS."""
    media = PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK, duration=198)

    item = _media_item(media, f"{_BASE_URL}/flow/s1/q1/q2/p1.flac/index.m3u8")

    assert item["metadata"]["sectionStartTimeInMedia"] == 0
    assert item["metadata"]["sectionDuration"] == 198


@pytest.mark.parametrize(
    ("extension", "content_type"), [("mp3", "audio/mp3"), ("wav", "audio/wav")]
)
def test_a_file_or_stream_is_loaded_by_its_extension(extension: str, content_type: str) -> None:
    """A url that is no HLS playlist is loaded in the codec of its extension."""
    media = PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK, duration=198)

    item = _media_item(media, f"{_BASE_URL}/single/s1/q1/q2/p1.{extension}")

    assert item["contentType"] == content_type
    assert "hlsSegmentFormat" not in item


@pytest.mark.parametrize(
    ("stream_url", "current_time"),
    [
        (f"{_BASE_URL}/flow/s1/q1/q2/p1.flac/index.m3u8", 0),
        (f"{_BASE_URL}/single/s1/q1/q2/p1.flac/index.m3u8", 0),
        (f"{_BASE_URL}/flow/s1/q1/q2/p1.mp3", None),
        (f"{_BASE_URL}/single/s1/q1/q2/p1.wav", None),
    ],
    ids=["flow_as_hls", "item_as_hls", "flow_stream", "file"],
)
async def test_an_hls_stream_is_loaded_from_its_start(
    stream_url: str, current_time: int | None
) -> None:
    """A receiver is told to start an HLS stream at its beginning, anything else as it starts."""
    fake = MagicMock()
    fake._pending_volume = None
    fake.provider.mass.streams.resolve_stream_url = AsyncMock(return_value=stream_url)
    fake._create_cc_media_item = MagicMock(return_value={})
    fake._launch_app = AsyncMock()

    await ChromecastPlayer.play_media(cast("ChromecastPlayer", fake), MagicMock())

    load = fake.cc.media_controller.send_message.call_args.kwargs["data"]
    assert load["type"] == "LOAD"
    assert load.get("currentTime") == current_time
    assert ("currentTime" in load) is (current_time is not None)


def _player(model_name: str, cast_type: str, manufacturer: str) -> ChromecastPlayer:
    """
    Build a Cast player for a device of the given model.

    :param model_name: Model name the device reports.
    :param cast_type: Cast type of the device (audio, cast or group).
    :param manufacturer: Manufacturer the device reports.
    """
    cast_info = ChromecastInfo(
        services=set(),
        uuid=uuid4(),
        model_name=model_name,
        friendly_name=model_name,
        host="10.0.0.10",
        port=8009,
        cast_type=cast_type,
        manufacturer=manufacturer,
    )
    provider = MagicMock(domain="chromecast", mass=mock_player_mass())
    return ChromecastPlayer(provider, str(cast_info.uuid), cast_info)


def _media_item(media: PlayerMedia, stream_url: str) -> dict[str, Any]:
    """
    Return the media item a Cast player of the Music Assistant app loads for a stream url.

    :param media: The media the stream plays.
    :param stream_url: The url the receiver gets the stream from.
    """
    # __init__ is skipped: it needs a provider, cast info and a live Chromecast connection
    player = cast("Any", ChromecastPlayer.__new__(ChromecastPlayer))
    player.mass = MagicMock()
    player._config = MagicMock()
    player._config.get_value.return_value = True
    player.mass.player_queues.get_item.return_value.extra_attributes = {"playback_speed": 1}
    item: dict[str, Any] = player._create_cc_media_item(media, stream_url)
    return item
