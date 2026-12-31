"""Tests for the codec of the stream URL of a player, from its playback quality settings."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.config_entries import ConfigEntry, PlayerConfig
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    MediaType,
    PlayerFeature,
    StreamType,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import DeviceInfo, PlayerMedia
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
    PlaybackQuality,
)
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.delivery import ItemDelivery
from music_assistant.providers.chromecast.player import ChromecastPlayer
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos_s1.player import SonosPlayer as SonosS1Player
from tests.common import MockProtocol, MockProvider

ENTRIES = [
    ConfigEntry(key=key, type=ConfigEntryType.STRING)
    for key in (
        CONF_PLAYBACK_QUALITY,
        CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
        CONF_RADIO_PLAYBACK_QUALITY,
    )
]


def _controller(values: dict[str, str]) -> StreamsController:
    """
    Return a streams controller with one configured HTTP output protocol.

    :param values: The stored settings of the protocol, by key.
    """
    controller = StreamsController.__new__(StreamsController)
    controller._base_url = "http://mass:8097"
    controller._boundary_mix_owners = {}
    controller.mass = mass = MagicMock()
    controller.audio = StreamsAudio(mass)
    controller._item_delivery = ItemDelivery(controller)
    mass.player_queues.get.return_value = SimpleNamespace(
        crossfade_enabled=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    mass.player_queues.get_item.return_value = None
    mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(session_id="session-1")
    protocol = MockProtocol(MockProvider("test", mass=mass), "player-1", "Player 1")
    protocol._attr_supported_features.add(PlayerFeature.ENQUEUE)
    raw = {"player_id": "player-1", "provider": "test", "values": values}
    protocol.set_config(cast("PlayerConfig", PlayerConfig.parse(ENTRIES, raw)))
    mass.players.get_output_protocol.return_value = protocol
    mass.players.get_playback_quirks_override.return_value = None
    return controller


def _media(media_type: MediaType) -> PlayerMedia:
    """Return queue media with the data needed to resolve its stream URL."""
    return PlayerMedia(
        uri="library://item/1",
        media_type=media_type,
        source_id="queue-1",
        queue_item_id="item-1",
        queue_session_id="session-1",
    )


def _station(
    controller: StreamsController, content_type: ContentType, codec_type: ContentType
) -> None:
    """
    Let the queue item of the controller hold the loaded stream details of a radio station.

    :param controller: The controller whose queue to fill.
    :param content_type: The container the station is known to send.
    :param codec_type: The codec the station is known to send.
    """
    streamdetails = StreamDetails(
        provider="radiobrowser",
        item_id="station",
        audio_format=AudioFormat(content_type=content_type, codec_type=codec_type),
        media_type=MediaType.RADIO,
        stream_type=StreamType.ICY,
        path="http://radio.example.com/stream",
    )
    mass = cast("MagicMock", controller.mass)
    mass.player_queues.get_item.return_value = SimpleNamespace(streamdetails=streamdetails)


@pytest.mark.parametrize(
    ("values", "expected_extension"),
    [
        ({CONF_PLAYBACK_QUALITY: "compressed"}, "mp3"),
        (
            {
                CONF_PLAYBACK_QUALITY: "compressed",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "lossless_uncompressed",
            },
            "wav",
        ),
        (
            {
                CONF_PLAYBACK_QUALITY: "lossless_uncompressed",
                CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "same_as_playback_quality",
            },
            "wav",
        ),
    ],
)
async def test_live_source_url_takes_the_codec_of_the_live_source_quality(
    values: dict[str, str], expected_extension: str
) -> None:
    """A live source on a player is streamed in the codec its playback quality setting picks."""
    controller = _controller(values)
    media = PlayerMedia(
        uri="fake_plugin://audio_source/main",
        media_type=MediaType.AUDIO_SOURCE,
        source_id="player-1",
        queue_session_id="source-session",
    )

    url = await controller.resolve_stream_url("player-1", media)

    assert url == f"http://mass:8097/source/source-session/player-1/player-1.{expected_extension}"


@pytest.mark.parametrize(
    ("playback_quality", "expected_extension"),
    [("lossless_uncompressed", "wav"), ("lossless_compressed", "flac"), ("compressed", "mp3")],
)
async def test_track_url_takes_the_codec_of_the_playback_quality(
    playback_quality: str, expected_extension: str
) -> None:
    """A track is streamed in the codec of the playback quality its protocol is set to."""
    controller = _controller(
        {
            CONF_PLAYBACK_QUALITY: playback_quality,
            CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "lossless_compressed",
            CONF_RADIO_PLAYBACK_QUALITY: "lossless_compressed",
        }
    )

    url = await controller.resolve_stream_url("player-1", _media(MediaType.TRACK))

    assert url == (
        f"http://mass:8097/single/session-1/queue-1/item-1/player-1.{expected_extension}"
    )


@pytest.mark.parametrize(
    ("content_type", "codec_type", "expected_extension"),
    [
        (ContentType.MP3, ContentType.UNKNOWN, "mp3"),
        (ContentType.AAC, ContentType.UNKNOWN, "mp3"),
        (ContentType.OGG, ContentType.VORBIS, "mp3"),
        # the provider said nothing, the codec comes from the stream itself once it started
        (ContentType.UNKNOWN, ContentType.MP3, "mp3"),
        (ContentType.UNKNOWN, ContentType.FLAC, "flac"),
        # a container that can also hold lossless audio tells nothing
        (ContentType.OGG, ContentType.UNKNOWN, "flac"),
        (ContentType.FLAC, ContentType.UNKNOWN, "flac"),
        (ContentType.UNKNOWN, ContentType.UNKNOWN, "flac"),
    ],
)
async def test_radio_url_follows_the_station(
    content_type: ContentType, codec_type: ContentType, expected_extension: str
) -> None:
    """A station known to be lossy plays compressed, any other in the playback quality."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})
    _station(controller, content_type, codec_type)

    url = await controller.resolve_stream_url("player-1", _media(MediaType.RADIO))

    assert url == (
        f"http://mass:8097/single/session-1/queue-1/item-1/player-1.{expected_extension}"
    )


async def test_radio_url_without_loaded_stream_details_takes_the_playback_quality() -> None:
    """A station whose stream details are not loaded yet plays in the playback quality."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})

    url = await controller.resolve_stream_url("player-1", _media(MediaType.RADIO))

    assert url == "http://mass:8097/single/session-1/queue-1/item-1/player-1.flac"


async def test_positional_radio_url_takes_the_playback_quality() -> None:
    """A position-based url is not tied to the station that is at that position now."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})
    _station(controller, ContentType.MP3, ContentType.UNKNOWN)

    url = await controller.resolve_stream_url("player-1", _media(MediaType.RADIO), queue_index=3)

    assert url == "http://mass:8097/single/session-1/queue-1/pos/3/player-1.flac"


def _loaded(
    controller: StreamsController, content_type: ContentType, codec_type: ContentType
) -> None:
    """
    Let the queue item of the controller hold the loaded stream details of an episode or a book.

    :param controller: The controller whose queue to fill.
    :param content_type: The container its source is known to be in.
    :param codec_type: The codec its source is known to be in.
    """
    streamdetails = StreamDetails(
        provider="podcastfeed",
        item_id="item",
        audio_format=AudioFormat(content_type=content_type, codec_type=codec_type),
        media_type=MediaType.PODCAST_EPISODE,
        stream_type=StreamType.HTTP,
        path="http://podcast.example.com/item",
    )
    mass = cast("MagicMock", controller.mass)
    mass.player_queues.get_item.return_value = SimpleNamespace(streamdetails=streamdetails)


FOLLOWS_ITS_SOURCE = pytest.mark.parametrize(
    "media_type", [MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK], ids=["episode", "audiobook"]
)


@FOLLOWS_ITS_SOURCE
@pytest.mark.parametrize(
    ("playback_quality", "content_type", "codec_type", "extension"),
    [
        # a lossy source goes out in the compressed level
        ("lossless_compressed", ContentType.MP3, ContentType.UNKNOWN, "mp3"),
        ("lossless_uncompressed", ContentType.M4B, ContentType.AAC, "mp3"),
        ("lossless_uncompressed", ContentType.OGG, ContentType.VORBIS, "mp3"),
        ("compressed", ContentType.MP3, ContentType.UNKNOWN, "mp3"),
        # a lossless source, or one that is not known to be lossy, in the playback quality
        ("lossless_compressed", ContentType.FLAC, ContentType.UNKNOWN, "flac"),
        ("lossless_uncompressed", ContentType.M4B, ContentType.ALAC, "wav"),
        ("lossless_uncompressed", ContentType.M4B, ContentType.UNKNOWN, "wav"),
        ("compressed", ContentType.FLAC, ContentType.UNKNOWN, "mp3"),
    ],
)
async def test_episode_and_audiobook_url_follow_their_source(
    media_type: MediaType,
    playback_quality: str,
    content_type: ContentType,
    codec_type: ContentType,
    extension: str,
) -> None:
    """A podcast episode or audiobook that is known to be lossy is streamed compressed."""
    controller = _controller({CONF_PLAYBACK_QUALITY: playback_quality})
    _loaded(controller, content_type, codec_type)

    url = await controller.resolve_stream_url("player-1", _media(media_type))

    assert url == f"http://mass:8097/single/session-1/queue-1/item-1/player-1.{extension}"


@FOLLOWS_ITS_SOURCE
async def test_a_setting_for_radio_does_not_apply_to_an_episode_or_audiobook(
    media_type: MediaType,
) -> None:
    """An episode and an audiobook have no playback quality setting of their own."""
    controller = _controller(
        {
            CONF_PLAYBACK_QUALITY: "lossless_compressed",
            CONF_RADIO_PLAYBACK_QUALITY: "lossless_uncompressed",
        }
    )
    _loaded(controller, ContentType.MP3, ContentType.UNKNOWN)

    url = await controller.resolve_stream_url("player-1", _media(media_type))

    assert url.endswith("/player-1.mp3")


# an item whose stream details are not loaded yet: an episode counts as lossy, an audiobook
# takes the playback quality, and both follow their source once it is known
NOT_LOADED_YET = pytest.mark.parametrize(
    ("media_type", "source", "unloaded_extension", "loaded_extension"),
    [
        (MediaType.PODCAST_EPISODE, ContentType.FLAC, "mp3", "flac"),
        (MediaType.AUDIOBOOK, ContentType.MP3, "flac", "mp3"),
    ],
    ids=["episode", "audiobook"],
)


@NOT_LOADED_YET
async def test_episode_and_audiobook_url_without_loaded_stream_details(
    media_type: MediaType, source: ContentType, unloaded_extension: str, loaded_extension: str
) -> None:
    """Nothing is known of a source before its stream details are loaded."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})

    before = await controller.resolve_stream_url("player-1", _media(media_type))
    _loaded(controller, source, ContentType.UNKNOWN)
    after = await controller.resolve_stream_url("player-1", _media(media_type))

    url = "http://mass:8097/single/session-1/queue-1/item-1/player-1"
    assert before == f"{url}.{unloaded_extension}"
    assert after == f"{url}.{loaded_extension}"


@pytest.mark.parametrize("loaded", [False, True], ids=["not-loaded", "loaded-without-a-codec"])
@pytest.mark.parametrize(
    ("queue_index", "path"), [(None, "item-1"), (3, "pos/3")], ids=["by-id", "by-position"]
)
@pytest.mark.parametrize("playback_quality", ["lossless_uncompressed", "lossless_compressed"])
async def test_episode_url_is_compressed_while_the_codec_of_its_source_is_not_known(
    playback_quality: str, queue_index: int | None, path: str, loaded: bool
) -> None:
    """An episode that is up next counts as lossy until its source tells its codec."""
    controller = _controller({CONF_PLAYBACK_QUALITY: playback_quality})
    if loaded:
        # as a podcast feed gives it before the source is opened
        _loaded(controller, ContentType.UNKNOWN, ContentType.UNKNOWN)

    url = await controller.resolve_stream_url(
        "player-1", _media(MediaType.PODCAST_EPISODE), queue_index=queue_index
    )

    assert url == f"http://mass:8097/single/session-1/queue-1/{path}/player-1.mp3"


@pytest.mark.parametrize(
    ("media_type", "source_codec", "before_extension", "after_extension"),
    [
        (MediaType.PODCAST_EPISODE, ContentType.FLAC, "mp3", "flac"),
        (MediaType.AUDIOBOOK, ContentType.MP3, "flac", "mp3"),
        (MediaType.RADIO, ContentType.MP3, "flac", "mp3"),
    ],
    ids=["episode", "audiobook", "radio"],
)
async def test_a_codec_that_is_not_known_yet_decides_nothing_for_the_session(
    media_type: MediaType,
    source_codec: ContentType,
    before_extension: str,
    after_extension: str,
) -> None:
    """A url that is made before the source told its codec does not stand for the session."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})
    _loaded(controller, ContentType.UNKNOWN, ContentType.UNKNOWN)

    before = await controller.resolve_stream_url("player-1", _media(media_type))
    stored = dict(controller._item_delivery._lossy_sources["queue-1"][1])
    _loaded(controller, ContentType.UNKNOWN, source_codec)
    after = await controller.resolve_stream_url("player-1", _media(media_type))

    assert before.endswith(f"/item-1/player-1.{before_extension}")
    assert stored == {}
    assert after.endswith(f"/item-1/player-1.{after_extension}")


async def test_a_track_url_does_not_follow_its_source() -> None:
    """A track is streamed in the playback quality, whatever its source is."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})
    _loaded(controller, ContentType.MP3, ContentType.UNKNOWN)

    url = await controller.resolve_stream_url("player-1", _media(MediaType.TRACK))

    assert url.endswith("/player-1.flac")


@FOLLOWS_ITS_SOURCE
async def test_an_item_keeps_the_codec_of_its_first_url_in_a_playback_session(
    media_type: MediaType,
) -> None:
    """A source that is probed after its item got a url does not change that url."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})
    # an item that is up next: its container can hold lossless audio as well
    _loaded(controller, ContentType.M4B, ContentType.UNKNOWN)

    before = await controller.resolve_stream_url("player-1", _media(media_type))
    _loaded(controller, ContentType.M4B, ContentType.AAC)
    after = await controller.resolve_stream_url("player-1", _media(media_type))
    next_session = _media(media_type)
    next_session.queue_session_id = "session-2"
    cast(
        "MagicMock", controller.mass
    ).player_queues.queue_data_or_none.return_value = SimpleNamespace(session_id="session-2")
    later = await controller.resolve_stream_url("player-1", next_session)

    assert before == after == "http://mass:8097/single/session-1/queue-1/item-1/player-1.flac"
    assert later == "http://mass:8097/single/session-2/queue-1/item-1/player-1.mp3"


@FOLLOWS_ITS_SOURCE
async def test_a_url_of_an_older_session_leaves_what_the_current_session_found(
    media_type: MediaType,
) -> None:
    """A speaker that still asks under the session before does not unsettle the current one."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})
    cast(
        "MagicMock", controller.mass
    ).player_queues.queue_data_or_none.return_value = SimpleNamespace(session_id="session-2")
    current, older = _media(media_type), _media(media_type)
    current.queue_session_id = "session-2"
    _loaded(controller, ContentType.M4B, ContentType.UNKNOWN)

    before = await controller.resolve_stream_url("player-1", current)
    await controller.resolve_stream_url("player-1", older)
    _loaded(controller, ContentType.M4B, ContentType.AAC)
    after = await controller.resolve_stream_url("player-1", current)

    assert before == after == "http://mass:8097/single/session-2/queue-1/item-1/player-1.flac"


@NOT_LOADED_YET
async def test_positional_episode_and_audiobook_url_follows_the_source_of_the_item_there(
    media_type: MediaType, source: ContentType, unloaded_extension: str, loaded_extension: str
) -> None:
    """A player that addresses its items by position is told the codec of each of them."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})

    unloaded = await controller.resolve_stream_url("player-1", _media(media_type), queue_index=3)
    _loaded(controller, source, ContentType.UNKNOWN)
    loaded = await controller.resolve_stream_url("player-1", _media(media_type), queue_index=3)

    url = "http://mass:8097/single/session-1/queue-1/pos/3/player-1"
    assert unloaded == f"{url}.{unloaded_extension}"
    assert loaded == f"{url}.{loaded_extension}"


@FOLLOWS_ITS_SOURCE
async def test_the_flow_stream_does_not_follow_the_item_it_starts_with(
    media_type: MediaType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queue in flow mode plays one stream, in the playback quality of its player."""
    controller = _controller({CONF_PLAYBACK_QUALITY: "lossless_compressed"})
    _loaded(controller, ContentType.MP3, ContentType.UNKNOWN)
    monkeypatch.setattr(MockProtocol, "flow_mode", property(lambda _self: True))

    url = await controller.resolve_stream_url("player-1", _media(media_type))

    assert url == "http://mass:8097/flow/session-1/queue-1/item-1/player-1.flac"


async def test_radio_url_takes_the_level_picked_for_radio() -> None:
    """A level picked for radio applies to a lossy station too."""
    controller = _controller(
        {
            CONF_PLAYBACK_QUALITY: "compressed",
            CONF_RADIO_PLAYBACK_QUALITY: "lossless_uncompressed",
        }
    )
    _station(controller, ContentType.MP3, ContentType.UNKNOWN)

    url = await controller.resolve_stream_url("player-1", _media(MediaType.RADIO))

    assert url == "http://mass:8097/single/session-1/queue-1/item-1/player-1.wav"


@pytest.mark.parametrize("player_class", [ChromecastPlayer, SonosS1Player])
def test_player_plays_live_sources_uncompressed_by_default(
    player_class: type[ChromecastPlayer | SonosS1Player],
) -> None:
    """Cast and Sonos S1 players default to the known-compatible low-latency WAV path."""
    protocol = player_class.__new__(player_class)

    assert protocol.default_live_source_quality is PlaybackQuality.LOSSLESS_UNCOMPRESSED


def test_sonos_plays_live_sources_uncompressed_by_default() -> None:
    """A Sonos speaker plays a live source as WAV unless picked otherwise: FLAC goes as HLS."""
    protocol = SonosPlayer.__new__(SonosPlayer)
    protocol._attr_device_info = DeviceInfo(model="Era 100", manufacturer="Sonos")

    assert protocol.live_source_codecs == {
        PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
        PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
        PlaybackQuality.COMPRESSED: ContentType.MP3,
    }
    assert protocol.default_live_source_quality is PlaybackQuality.LOSSLESS_UNCOMPRESSED
    assert protocol.live_sources_can_follow_playback_quality is True


@pytest.mark.parametrize(
    ("codec", "head_start"),
    [(ContentType.WAV, 1), (ContentType.PCM_S16LE, 1), (ContentType.MP3, 0)],
)
def test_sonos_starts_a_lossless_live_stream_a_second_ahead(
    codec: ContentType, head_start: float
) -> None:
    """A speaker gives up on a lossless stream with nothing ahead; MP3 is left as it comes."""
    protocol = SonosPlayer.__new__(SonosPlayer)

    assert protocol.live_stream_head_start(codec) == head_start
