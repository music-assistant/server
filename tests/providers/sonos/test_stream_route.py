"""
Tests for the route a Sonos speaker gets a queue item over.

A queue item goes through the speaker's cloud queue. A stream without an end (a queue in
flow mode, a radio station, a live source, the stream of a universal group) follows its codec:
lossless it is an item of the cloud queue, compressed it goes over the speaker's stream url.
"""

from types import MethodType
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, PlayerType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
)
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.hls_stream import is_hls_url, stream_url_codec
from music_assistant.models.player import DeviceInfo, Player
from music_assistant.models.player_protocol import Delivery
from music_assistant.providers.sonos.player import SonosPlayer
from tests.providers.sonos.test_cloud_queue import (
    QUEUE_ID,
    _loads_into_a_session,
    _make_cloud_queue,
    _make_player,
    _make_queue_item,
)

if TYPE_CHECKING:
    from music_assistant_models.queue_item import QueueItem

BASE_URL = "http://192.168.1.10:8097"
SINGLE_URL = f"{BASE_URL}/single/session-2/{QUEUE_ID}/item0/sonos_player"
FLOW_URL = f"{BASE_URL}/flow/session-2/{QUEUE_ID}/item0/sonos_player"
# the player of a universal group the speaker is a member of, and the stream it hands the speaker
GROUP_ID = "ugp_group"
GROUP_STREAM_URL = f"{BASE_URL}/ugp/{GROUP_ID}"


def _make_speaker(
    monkeypatch: pytest.MonkeyPatch,
    playback_quality: str | None = None,
    *,
    flow_mode: bool = False,
    live_source_quality: str | None = None,
    radio_quality: str | None = None,
) -> tuple[SonosPlayer, MagicMock]:
    """
    Create a speaker whose stream urls come from the real streams controller.

    :param monkeypatch: The fixture that sets the flow mode of the speaker.
    :param playback_quality: The playback quality level picked for the speaker, None for
        its default.
    :param flow_mode: Whether the speaker plays its queue in flow mode.
    :param live_source_quality: The playback quality picked for live sources, None for its
        default.
    :param radio_quality: The playback quality picked for radio, None for its default.
    """
    player, _ = _make_player([_make_queue_item("item0")])
    settings = {
        CONF_PLAYBACK_QUALITY: playback_quality,
        CONF_LIVE_SOURCE_PLAYBACK_QUALITY: live_source_quality,
        CONF_RADIO_PLAYBACK_QUALITY: radio_quality,
    }
    cast("MagicMock", player.config).get_value = MagicMock(
        side_effect=lambda key, default=None: settings.get(key) or default
    )
    monkeypatch.setattr(SonosPlayer, "flow_mode", property(lambda _self: flow_mode))
    mass = cast("MagicMock", player.mass)
    mass.players.get_output_protocol.return_value = player
    mass.streams.base_url = BASE_URL
    queue = mass.player_queues.queue
    queue.crossfade_enabled = False
    queue.overlay_enabled = False
    mass.streams._item_delivery._lossy_sources = {}
    for name in ("resolve_stream_url",):
        setattr(mass.streams, name, MethodType(getattr(StreamsController, name), mass.streams))
    player._provider = MagicMock()
    player._provider.mass = mass
    group = MagicMock()
    group.active_session_id = None
    _loads_into_a_session(group)

    async def _play_stream_url(*_args: object, **_kwargs: object) -> None:
        group.active_session_id = "stream-session"

    group.play_stream_url = AsyncMock(side_effect=_play_stream_url)
    client = MagicMock()
    client.player.is_passive = False
    client.player.group = group
    player.client = client
    return player, group


def _make_soundbar(monkeypatch: pytest.MonkeyPatch) -> tuple[SonosPlayer, MagicMock]:
    """Create a soundbar that plays 5.1 and is set to it, as `_make_speaker` does a speaker."""
    player, group = _make_speaker(monkeypatch)
    player._attr_device_info = DeviceInfo(model="Beam", manufacturer="Sonos", model_id="S31")
    # the choice of the channel count is that of the real streams controller
    audio = cast("MagicMock", player.mass).streams.audio
    for name in ("requested_channel_count", "stream_channel_count"):
        setattr(audio, name, MethodType(getattr(StreamsAudio, name), audio))
    audio.get_output_channels.return_value = "5.1"
    return player, group


def _media(media_type: MediaType, item_id: str = "item0") -> PlayerMedia:
    """Return the media of a queue item to play."""
    return PlayerMedia(
        uri="library://item/0",
        media_type=media_type,
        title="Item",
        source_id=QUEUE_ID,
        queue_item_id=item_id,
        queue_session_id="session-2",
    )


def _live_source_media() -> PlayerMedia:
    """Return the media of a live source that plays on the speaker itself."""
    return PlayerMedia(
        uri="plugin://audio_source/line_in",
        media_type=MediaType.AUDIO_SOURCE,
        title="Line-in",
        source_id="line_in",
        queue_session_id="source-session",
    )


def _group_stream_media() -> PlayerMedia:
    """Return the media a universal group hands the speaker as one of its members."""
    return PlayerMedia(
        uri=f"{GROUP_STREAM_URL}.mp3?player_id=sonos_member",
        media_type=MediaType.FLOW_STREAM,
        title="Group",
        source_id=GROUP_ID,
        queue_session_id="ugp-session",
    )


def _join_group(player: SonosPlayer) -> MagicMock:
    """
    Make the speaker a member of a universal group that plays, and return the group's protocol.

    The group hands out its stream in the codec of the speaker's playback quality, and plays it
    to the speaker for as long as its plays_shared_stream says so.
    """
    group_protocol = MagicMock()
    group_protocol.get_shared_stream_url.side_effect = lambda media, protocol: media.uri.replace(
        ".mp3?",
        f".{protocol.deliverable_codec(protocol.output_codec, (Delivery.STREAM,)).value}?",
    )
    group_protocol.plays_shared_stream.return_value = True
    cast("MagicMock", player.mass).players.get_player.return_value = MagicMock(
        own_protocol=group_protocol
    )
    return group_protocol


def _set_queue(player: SonosPlayer, *media_types: MediaType) -> None:
    """Let the queue of the speaker hold one item of each given media type, in that order."""
    queues = cast("Any", player.mass.player_queues)
    queues.items = [_make_queue_item(f"item{i}") for i in range(len(media_types))]
    types = {f"item{i}": media_type for i, media_type in enumerate(media_types)}

    async def _player_media(queue_item: QueueItem) -> PlayerMedia:
        return _media(types[queue_item.queue_item_id], queue_item.queue_item_id)

    queues.player_media_from_queue_item = _player_media


def _set_tracks(player: SonosPlayer, *channels: int) -> None:
    """Let the queue of the speaker hold a track of each given channel count, in that order."""
    _set_queue(player, *(MediaType.TRACK for _ in channels))
    for queue_item, count in zip(
        cast("Any", player.mass.player_queues).items, channels, strict=True
    ):
        queue_item.media_item = MagicMock(media_type=MediaType.TRACK, uri="library://track/0")
        queue_item.streamdetails = StreamDetails(
            provider="filesystem",
            item_id=queue_item.queue_item_id,
            audio_format=AudioFormat(content_type=ContentType.FLAC, channels=count),
            media_type=MediaType.TRACK,
            stream_type=StreamType.LOCAL_FILE,
            path="/music/track.flac",
            duration=180,
            allow_seek=True,
        )


def _media_of_load(player: SonosPlayer, load: str) -> PlayerMedia:
    """Return the media of a load of the given kind, with what the speaker needs to play it."""
    if load == "a live source it plays":
        return _live_source_media()
    if load == "the stream of its universal group":
        _join_group(player)
        return _group_stream_media()
    if load == "an announcement":
        cast("MagicMock", player.mass).streams.get_announcement_duration = AsyncMock(return_value=3)
        return PlayerMedia(uri=f"{BASE_URL}/announcement/x.flac", media_type=MediaType.ANNOUNCEMENT)
    if load == "a radio station of the queue":
        return _media(MediaType.RADIO)
    if load == "a live source of the queue":
        return _media(MediaType.AUDIO_SOURCE)
    return _media(MediaType.TRACK)


@pytest.mark.parametrize("media_type", [MediaType.RADIO, MediaType.AUDIO_SOURCE])
async def test_a_compressed_item_without_an_end_plays_over_the_stream_url(
    monkeypatch: pytest.MonkeyPatch, media_type: MediaType
) -> None:
    """A radio station or live source in a compressed codec is one stream in that codec."""
    player, group = _make_speaker(monkeypatch, "compressed", live_source_quality="compressed")

    await player.play_media(_media(media_type))

    group.play_cloud_queue.assert_not_awaited()
    group.play_stream_url.assert_awaited_once()
    assert group.play_stream_url.await_args.args[0] == f"{SINGLE_URL}.mp3"
    assert player.cloud_queue_id is None
    assert player._playing_queue_id() == QUEUE_ID
    assert player._queue_session_id == "stream-session"


@pytest.mark.parametrize(
    ("playback_quality", "extension"),
    [
        (None, "flac/index.m3u8?round=0"),
        ("lossless_uncompressed", "wav"),
        ("lossless_compressed", "flac/index.m3u8?round=0"),
    ],
)
async def test_a_lossless_radio_station_plays_out_of_the_cloud_queue(
    monkeypatch: pytest.MonkeyPatch, playback_quality: str | None, extension: str
) -> None:
    """A radio station in a lossless codec stays an item of the cloud queue, in that codec."""
    player, group = _make_speaker(monkeypatch, playback_quality)

    await player.play_media(_media(MediaType.RADIO))

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()
    assert player.cloud_queue_id == QUEUE_ID
    window = await player.build_cloud_queue_window(None)
    assert window.items[0].uri.endswith(f".{extension}")


async def test_a_station_known_to_be_lossy_plays_over_the_stream_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A station that sends lossy audio follows the station: compressed, over the stream url."""
    player, group = _make_speaker(monkeypatch)
    queue_item = cast("Any", player.mass.player_queues).items[0]
    queue_item.streamdetails = StreamDetails(
        provider="radiobrowser",
        item_id="station",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.RADIO,
        stream_type=StreamType.ICY,
        path="http://radio.example.com/stream",
    )

    await player.play_media(_media(MediaType.RADIO))

    group.play_cloud_queue.assert_not_awaited()
    assert group.play_stream_url.await_args.args[0] == f"{SINGLE_URL}.mp3"


async def test_a_radio_station_sent_lossless_plays_out_of_the_cloud_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The codec a stream really gets decides, not the playback quality level alone."""
    player, group = _make_speaker(monkeypatch, "compressed", radio_quality="lossless_uncompressed")

    await player.play_media(_media(MediaType.RADIO))

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()


@pytest.mark.parametrize(
    ("extension", "plays_as_stream"), [("mp3", True), ("flac", False), ("wav", False)]
)
async def test_the_codec_is_read_from_the_path_of_the_stream_url(
    monkeypatch: pytest.MonkeyPatch, extension: str, plays_as_stream: bool
) -> None:
    """A query string behind the stream url does not hide the codec of the stream."""
    player, group = _make_speaker(monkeypatch)
    cast("MagicMock", player.mass).streams.resolve_stream_url = AsyncMock(
        return_value=f"{SINGLE_URL}.{extension}?player_id=sonos.player"
    )

    await player.play_media(_media(MediaType.RADIO))

    assert group.play_stream_url.await_count == (1 if plays_as_stream else 0)
    assert group.play_cloud_queue.await_count == (0 if plays_as_stream else 1)


async def test_a_compressed_track_plays_out_of_the_cloud_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track has an end, so it stays an item of the cloud queue in any codec."""
    player, group = _make_speaker(monkeypatch, "compressed")

    await player.play_media(_media(MediaType.TRACK))

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()
    assert player.cloud_queue_id == QUEUE_ID


async def test_a_lossless_radio_station_on_a_speaker_in_flow_mode_stays_lossless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A radio station is no part of the flow stream: it is a cloud queue item in its codec."""
    player, group = _make_speaker(monkeypatch, flow_mode=True)
    # the track behind it is a flow stream, which is a load of its own
    _set_queue(player, MediaType.RADIO, MediaType.TRACK)

    await player.play_media(_media(MediaType.RADIO))

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()
    assert player.plays_flow_item is False
    window = await player.build_cloud_queue_window(None)
    assert window.includes_end is True
    assert [x.uri for x in window.items] == [
        f"{BASE_URL}/single/session-2/{QUEUE_ID}/pos/0/sonos_player.flac/index.m3u8?round=0"
    ]


@pytest.mark.parametrize(
    ("playback_quality", "extension"),
    [
        (None, "flac/index.m3u8"),
        ("lossless_uncompressed", "wav"),
        ("lossless_compressed", "flac/index.m3u8"),
    ],
)
async def test_a_lossless_queue_in_flow_mode_plays_as_one_cloud_queue_item(
    monkeypatch: pytest.MonkeyPatch, playback_quality: str | None, extension: str
) -> None:
    """A flow stream in a lossless codec is the one item of the cloud queue, in that codec."""
    player, group = _make_speaker(monkeypatch, playback_quality, flow_mode=True)

    await player.play_media(_media(MediaType.TRACK))

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()
    generation = player.cloud_queue_item_generation
    assert group.play_cloud_queue.await_args.kwargs["item_id"] == f"flow@{generation}"
    assert player.plays_flow_item is True
    assert player.cloud_queue_id == QUEUE_ID
    assert player._flow_queue_id is None
    assert player._queue_session_id == "loaded-session"
    window = await player.build_cloud_queue_window(f"flow@{generation}")
    assert window.wire_ids == [f"flow@{generation}"]
    assert (window.includes_beginning, window.includes_end) == (True, True)
    assert [x.uri for x in window.items] == [f"{FLOW_URL}.{extension}"]


async def test_a_compressed_queue_in_flow_mode_plays_over_the_stream_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flow stream in a compressed codec is one stream over the stream url, in that codec."""
    player, group = _make_speaker(monkeypatch, "compressed", flow_mode=True)

    await player.play_media(_media(MediaType.TRACK))

    group.play_cloud_queue.assert_not_awaited()
    assert group.play_stream_url.await_args.args[0] == f"{FLOW_URL}.mp3"
    assert player.plays_flow_item is False
    assert player.cloud_queue_id is None
    assert player._playing_queue_id() == QUEUE_ID


@pytest.mark.parametrize("playback_quality", [None, "lossless_compressed", "compressed"])
async def test_a_compressed_live_source_on_the_speaker_itself_plays_its_stream_as_mp3(
    monkeypatch: pytest.MonkeyPatch, playback_quality: str | None
) -> None:
    """A live source picked compressed goes over the stream url as MP3, as before."""
    player, group = _make_speaker(monkeypatch, playback_quality, live_source_quality="compressed")

    await player.play_media(_live_source_media())

    group.play_cloud_queue.assert_not_awaited()
    assert group.play_stream_url.await_args.args[0] == (
        f"{BASE_URL}/source/source-session/line_in/sonos_player.mp3"
    )
    assert player._stream_media is None


@pytest.mark.parametrize(
    ("playback_quality", "live_source_quality", "extension"),
    [
        (None, None, "wav"),
        ("compressed", None, "wav"),
        (None, "lossless_uncompressed", "wav"),
        (None, "lossless_compressed", "flac/index.m3u8"),
        ("lossless_compressed", "same_as_playback_quality", "flac/index.m3u8"),
    ],
)
async def test_a_lossless_live_source_on_the_speaker_itself_is_the_one_cloud_queue_item(
    monkeypatch: pytest.MonkeyPatch,
    playback_quality: str | None,
    live_source_quality: str | None,
    extension: str,
) -> None:
    """A live source goes out as WAV, or as FLAC in HLS, the only item of a cloud queue."""
    player, group = _make_speaker(
        monkeypatch, playback_quality, live_source_quality=live_source_quality
    )

    await player.play_media(_live_source_media())

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()
    assert group.play_cloud_queue.await_args.args[0] == (
        f"{BASE_URL}/sonos_queue/sonos_player/v2.3/"
    )
    generation = player.cloud_queue_item_generation
    assert group.play_cloud_queue.await_args.kwargs["item_id"] == f"stream@{generation}"
    # no queue of ours plays
    assert player.cloud_queue_id is None
    assert player._playing_queue_id() is None
    window = await player.build_cloud_queue_window(f"stream@{generation}")
    assert window.wire_ids == [f"stream@{generation}"]
    assert (window.includes_beginning, window.includes_end) == (True, True)
    [item] = window.items
    assert item.uri == f"{BASE_URL}/source/source-session/line_in/sonos_player.{extension}"
    assert (item.duration, item.stream_duration) == (None, None)


@pytest.mark.parametrize("playback_quality", [None, "lossless_uncompressed", "lossless_compressed"])
async def test_a_lossless_universal_group_stream_is_the_one_cloud_queue_item(
    monkeypatch: pytest.MonkeyPatch, playback_quality: str | None
) -> None:
    """A member plays the stream of its group as WAV: it takes FLAC only as HLS, which it is not."""
    player, group = _make_speaker(monkeypatch, playback_quality)
    _join_group(player)

    await player.play_media(_group_stream_media())

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()
    assert group.play_cloud_queue.await_args.args[0] == (
        f"{BASE_URL}/sonos_queue/sonos_player/v2.3/"
    )
    generation = player.cloud_queue_item_generation
    assert group.play_cloud_queue.await_args.kwargs["item_id"] == f"stream@{generation}"
    assert player.cloud_queue_id is None
    assert player._playing_queue_id() is None
    window = await player.build_cloud_queue_window(f"stream@{generation}")
    assert window.wire_ids == [f"stream@{generation}"]
    assert (window.includes_beginning, window.includes_end) == (True, True)
    [item] = window.items
    assert item.uri == f"{GROUP_STREAM_URL}.wav?player_id=sonos_member"
    assert (item.duration, item.stream_duration) == (None, None)


async def test_a_compressed_universal_group_stream_plays_over_the_stream_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the compressed level a member plays the stream of its group as MP3, as before."""
    player, group = _make_speaker(monkeypatch, "compressed")
    _join_group(player)

    await player.play_media(_group_stream_media())

    group.play_cloud_queue.assert_not_awaited()
    assert group.play_stream_url.await_args.args[0] == (
        f"{GROUP_STREAM_URL}.mp3?player_id=sonos_member"
    )
    assert player._stream_media is None


@pytest.mark.parametrize(
    ("extension", "asked_as"), [("flac", "mp3"), ("wav", "mp3"), ("mp3", "mp3"), ("aac", "aac")]
)
async def test_a_lossless_stream_that_reaches_the_stream_url_is_asked_for_as_mp3(
    monkeypatch: pytest.MonkeyPatch, extension: str, asked_as: str
) -> None:
    """A stream without a source has no cloud queue item, so a lossless one goes as MP3."""
    player, group = _make_speaker(monkeypatch)
    media = PlayerMedia(
        uri=f"{GROUP_STREAM_URL}.{extension}?player_id=sonos_player",
        media_type=MediaType.FLOW_STREAM,
        title="Group",
    )

    await player.play_media(media)

    group.play_cloud_queue.assert_not_awaited()
    assert group.play_stream_url.await_args.args[0] == (
        f"{GROUP_STREAM_URL}.{asked_as}?player_id=sonos_player"
    )


async def test_a_lossless_announcement_keeps_its_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    """An announcement has an end: it plays out of the cloud queue in the codec it comes in."""
    player, group = _make_speaker(monkeypatch)
    cast("MagicMock", player.mass).streams.get_announcement_duration = AsyncMock(return_value=3)

    await player.play_media(
        PlayerMedia(uri=f"{BASE_URL}/announcement/x.flac", media_type=MediaType.ANNOUNCEMENT)
    )

    group.play_stream_url.assert_not_awaited()
    window = await player.build_cloud_queue_window(None)
    assert [x.uri for x in window.items] == [f"{BASE_URL}/announcement/x.flac"]


async def test_a_lossless_track_keeps_its_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    """A track has an end: it plays out of the cloud queue in the codec of its quality."""
    player, group = _make_speaker(monkeypatch, "lossless_compressed")

    await player.play_media(_media(MediaType.TRACK))

    group.play_stream_url.assert_not_awaited()
    window = await player.build_cloud_queue_window(None)
    assert window.items[0].uri.endswith(".flac/index.m3u8?round=0")


async def test_an_announcement_at_the_compressed_level_plays_out_of_the_cloud_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An announcement has an end, so it stays a cloud queue of one item."""
    player, group = _make_speaker(monkeypatch, "compressed")
    cast("MagicMock", player.mass).streams.get_announcement_duration = AsyncMock(return_value=3)

    await player.play_media(
        PlayerMedia(uri=f"{BASE_URL}/announcement/x.mp3", media_type=MediaType.ANNOUNCEMENT)
    )

    group.play_stream_url.assert_not_awaited()
    group.play_cloud_queue.assert_awaited_once()


async def test_the_next_item_is_not_enqueued_on_a_speaker_that_plays_one_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker that plays a stream has no cloud queue to read the next item from."""
    player, group = _make_speaker(monkeypatch, "compressed")
    refresh = AsyncMock()
    monkeypatch.setattr(player, "refresh_cloud_queue", refresh)
    await player.play_media(_media(MediaType.RADIO))

    next_media = _media(MediaType.TRACK)
    next_media.queue_item_id = "item1"
    await player.enqueue_next_media(next_media)

    refresh.assert_not_awaited()
    assert player.cloud_queue_id is None
    group.play_cloud_queue.assert_not_awaited()


async def test_a_track_started_from_a_playing_radio_stream_loads_the_cloud_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step from a compressed radio station to a track goes back to the cloud queue."""
    player, group = _make_speaker(monkeypatch, "compressed")
    await player.play_media(_media(MediaType.RADIO))

    await player.play_media(_media(MediaType.TRACK))

    group.play_cloud_queue.assert_awaited_once()
    assert player.cloud_queue_id == QUEUE_ID
    assert player._flow_queue_id is None
    assert player._queue_session_id == "loaded-session"


@pytest.mark.parametrize("media_type", [MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK])
@pytest.mark.parametrize(
    ("playback_quality", "source", "extension", "content_type", "policies"),
    [
        # a lossy source goes out as an MP3 file, whatever the playback quality of the speaker
        (None, ContentType.MP3, "mp3", "audio/mpeg", {"canSeek": True}),
        ("lossless_compressed", ContentType.MP3, "mp3", "audio/mpeg", {"canSeek": True}),
        # a lossless one in the playback quality: FLAC as an HLS stream, WAV as a file
        (
            None,
            ContentType.FLAC,
            "flac/index.m3u8?round=0",
            "application/vnd.apple.mpegurl",
            {"canSeek": True},
        ),
        ("lossless_uncompressed", ContentType.FLAC, "wav", "audio/wav", {"canSeek": True}),
    ],
)
async def test_an_episode_or_audiobook_in_the_cloud_queue_follows_its_source(
    monkeypatch: pytest.MonkeyPatch,
    media_type: MediaType,
    playback_quality: str | None,
    source: ContentType,
    extension: str,
    content_type: str,
    policies: dict[str, bool] | None,
) -> None:
    """The speaker is told the codec of an episode or audiobook with the item of its window."""
    player, _ = _make_speaker(monkeypatch, playback_quality)
    _set_queue(player, media_type)
    queue_item = cast("Any", player.mass.player_queues).items[0]
    queue_item.media_item = MagicMock(media_type=media_type, uri="library://item/0")
    queue_item.streamdetails = StreamDetails(
        provider="podcastfeed",
        item_id="item0",
        audio_format=AudioFormat(content_type=source),
        media_type=media_type,
        stream_type=StreamType.HTTP,
        path="http://podcast.example.com/item0",
        duration=180,
        allow_seek=True,
    )
    # the item that starts: its source is open and told how long its audio is
    queue_item.streamdetails.buffer = AudioBuffer(
        AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
    )
    queue_item.streamdetails.buffer.source_length_read = True

    await player.play_media(_media(media_type))
    window = await player.build_cloud_queue_window(None)
    item = _make_cloud_queue()._parse_sonos_queue_item(player, window.items[0], "item0@0")

    assert window.items[0].uri.endswith(f"/pos/0/{player.protocol_id}.{extension}")
    assert item["track"]["contentType"] == content_type
    assert item.get("policies") == policies


async def test_a_track_goes_out_as_an_hls_stream_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker gets a track in FLAC as an HLS playlist, which it may seek in."""
    player, _ = _make_speaker(monkeypatch)
    _set_queue(player, MediaType.TRACK)
    queue_item = cast("Any", player.mass.player_queues).items[0]
    queue_item.media_item = MagicMock(media_type=MediaType.TRACK, uri="library://track/0")

    await player.play_media(_media(MediaType.TRACK))
    window = await player.build_cloud_queue_window(None)
    item = _make_cloud_queue()._parse_sonos_queue_item(player, window.items[0], "item0@0")

    assert window.items[0].uri.endswith(f"/pos/0/{player.protocol_id}.flac/index.m3u8?round=0")
    assert item["track"]["contentType"] == "application/vnd.apple.mpegurl"
    assert item.get("policies") == {"canSeek": True}
    assert player.is_served_in_parts("item0")


async def test_a_5_1_track_goes_to_a_soundbar_as_an_item_like_any_hls_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5.1 track goes out in Dolby Digital Plus, the stereo track behind it in FLAC."""
    player, group = _make_soundbar(monkeypatch)
    _set_tracks(player, 6, 2)

    await player.play_media(_media(MediaType.TRACK))
    window = await player.build_cloud_queue_window(None)
    surround, stereo = (
        _make_cloud_queue()._parse_sonos_queue_item(player, media, "wire id")
        for media in window.items
    )

    group.play_cloud_queue.assert_awaited_once()
    surround_url, stereo_url = (item["track"].pop("mediaUrl") for item in (surround, stereo))
    assert surround_url.endswith(f"/pos/0/{player.protocol_id}.eac3/index.m3u8?round=0")
    assert stereo_url.endswith(f"/pos/1/{player.protocol_id}.flac/index.m3u8?round=0")
    assert surround == stereo
    assert surround["track"]["contentType"] == "application/vnd.apple.mpegurl"
    assert surround["policies"] == {"canSeek": True}
    assert player.is_served_in_parts("item0")


async def test_a_5_1_track_further_on_plays_in_5_1_out_of_the_window_the_speaker_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track that is not known yet is told as FLAC, and that url plays it in 5.1 all the same."""
    player, _ = _make_soundbar(monkeypatch)
    _set_tracks(player, 6, 6, 6)
    third = cast("Any", player.mass.player_queues).items[2]
    details, third.streamdetails = third.streamdetails, None

    await player.play_media(_media(MediaType.TRACK))
    window = await player.build_cloud_queue_window(None)
    # its stream details are loaded by the time the speaker fetches it
    third.streamdetails = details
    told = [stream_url_codec(media.uri) for media in window.items]
    delivery = player.mass.streams._item_delivery

    assert told == [ContentType.EAC3, ContentType.EAC3, ContentType.FLAC]
    assert all(is_hls_url(media.uri) for media in window.items)
    assert delivery.hls_codec(player, third, told[2]) == ContentType.EAC3


async def test_an_episode_that_is_up_next_is_told_as_an_mp3_file_before_its_source_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The item of the window names what the request for its audio is expected to get."""
    player, _ = _make_speaker(monkeypatch)
    _set_queue(player, MediaType.TRACK, MediaType.PODCAST_EPISODE)
    episode = cast("Any", player.mass.player_queues).items[1]
    episode.media_item = MagicMock(media_type=MediaType.PODCAST_EPISODE, uri="library://item/1")
    # as a podcast feed gives it: its codec and its length come with the source, once open
    episode.streamdetails = StreamDetails(
        provider="podcastfeed",
        item_id="item1",
        audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
        media_type=MediaType.PODCAST_EPISODE,
        stream_type=StreamType.HTTP,
        path="http://podcast.example.com/item1",
        duration=180,
        allow_seek=True,
    )

    await player.play_media(_media(MediaType.TRACK))
    window = await player.build_cloud_queue_window(None)
    item = _make_cloud_queue()._parse_sonos_queue_item(player, window.items[1], "item1@1")

    assert window.items[1].uri.endswith(f"/pos/1/{player.protocol_id}.mp3")
    assert item["track"]["contentType"] == "audio/mpeg"
    assert item.get("policies") == {"canSeek": True}


@pytest.mark.parametrize("quality", ["compressed", "lossless_compressed", "lossless_uncompressed"])
@pytest.mark.parametrize(
    ("load", "queue_player", "renderer"),
    [
        ("a track of the queue", "its own", QUEUE_ID),
        ("the queue in flow mode", "its own", QUEUE_ID),
        ("a radio station of the queue", "its own", QUEUE_ID),
        ("a live source of the queue", "its own", QUEUE_ID),
        ("a track of the queue", "a group", QUEUE_ID),
        ("the queue in flow mode", "a group", QUEUE_ID),
        ("a track of the queue", "another player", "sonos_player"),
        ("the queue in flow mode", "another player", "sonos_player"),
        ("a radio station of the queue", "another player", "sonos_player"),
        ("a live source of the queue", "another player", "sonos_player"),
        ("a live source it plays", None, "sonos_player"),
        ("the stream of its universal group", None, "sonos_player"),
        ("an announcement", None, None),
    ],
)
async def test_the_items_of_a_cloud_load_are_asked_for_under_the_queue_and_else_the_speaker(
    monkeypatch: pytest.MonkeyPatch,
    quality: str,
    load: str,
    queue_player: str | None,
    renderer: str | None,
) -> None:
    """
    Test what a cloud load serves names the queue only for the speaker's own queue or a group's.

    An item of any other player's queue, as a member's queue its group plays through this
    speaker, names the speaker, and so does what is no queue item. The route probe and a stream
    over the stream url name the speaker in every case. A queue is read under the path with the
    speaker's tag, whoever it belongs to.
    """
    player, group = _make_speaker(
        monkeypatch,
        quality,
        flow_mode=load == "the queue in flow mode",
        live_source_quality=quality,
        radio_quality=quality,
    )
    if queue_player is not None:
        bound = MagicMock(
            spec=Player,
            type=PlayerType.GROUP if queue_player == "a group" else PlayerType.PLAYER,
            active_output_protocol=None,
        )
        if queue_player == "its own":
            player._player = bound
            bound.own_protocol = player
        cast("MagicMock", player.mass).players.get_player.side_effect = {QUEUE_ID: bound}.get
    media = _media_of_load(player, load)
    streams = cast("MagicMock", player.mass).streams
    resolve = streams.resolve_stream_url
    renderers: list[str] = []

    async def _resolve(renderer_id: str, *args: Any, **kwargs: Any) -> str:
        renderers.append(renderer_id)
        return cast("str", await resolve(renderer_id, *args, **kwargs))

    streams.resolve_stream_url = _resolve

    await player.play_media(media)
    if group.play_cloud_queue.await_count:
        await player.build_cloud_queue_window(None)
        cloud_queue_url = group.play_cloud_queue.await_args.args[0]
        assert cloud_queue_url == (
            f"{BASE_URL}/sonos_queue/{QUEUE_ID}/{player.cloud_queue_path_tag}/v2.3/"
            if queue_player is not None
            else f"{BASE_URL}/sonos_queue/sonos_player/v2.3/"
        )

    if renderer is None:
        assert renderers == []
    else:
        probe, *served = renderers
        assert probe == player.protocol_id
        assert set(served) == {
            renderer if group.play_cloud_queue.await_count else player.protocol_id
        }
