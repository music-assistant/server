"""
Tests for a Bluesound player that plays a queue track by track.

A track in WAV or MP3 goes out as a file with its exact length, one in FLAC as a stream that is
held open until the player played it out. The player is polled every second near the end of a
track so the queue starts the next one without a long silence.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    QueueOption,
    StreamType,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails
from pyblu import Status

from music_assistant.constants import CONF_PLAYBACK_METHOD, CONF_PLAYBACK_QUALITY, PlaybackMethod
from music_assistant.constants import PlaybackQuality as Quality
from music_assistant.controllers.config.players import create_playback_quality_config_entry
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.queue_stream_requests import QueueStreamRequests
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import Delivery
from music_assistant.providers.bluesound.const import (
    END_OF_TRACK_POLL_INTERVAL,
    MAX_CONNECTING_POLLS,
    PLAYBACK_POLL_INTERVAL,
)
from music_assistant.providers.bluesound.player import BluesoundPlayer
from tests.common import MockProvider
from tests.scenarios.harness import Scenario

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator

    from music_assistant.providers.bluesound.provider import BluesoundDiscoveryInfo

BASE_URL = "http://192.168.1.2:8097"
TRACK_URL = f"{BASE_URL}/single/session1/queue1/q1/speaker.wav"
FLAC_TRACK_URL = f"{BASE_URL}/single/session1/queue1/q1/speaker.flac"
FLOW_URL = f"{BASE_URL}/flow/session1/queue1/q1/speaker.wav"
TRACK_LENGTH = 200
PROTOCOL_ID = "00:11:22:aa:bb:cc"
DISCOVERY_INFO: BluesoundDiscoveryInfo = {
    "_objectType": "",
    "ip_address": "192.168.1.61",
    "port": "11000",
    "mac": PROTOCOL_ID,
    "model": "NODE",
}


class _BluosDevice:
    """A BluOS player that reports position 0 while it plays the last second of a track."""

    track_length = 60

    def __init__(self, scenario: Scenario) -> None:
        """
        Initialize the device.

        :param scenario: The scenario whose clock the device plays by.
        """
        self.base_url = "http://192.168.1.61:11000"
        self.played_urls: list[str] = []
        self.sync_status = AsyncMock(
            return_value=MagicMock(leader=None, followers=None, volume=20, mute=False)
        )
        self.sync_status.return_value.name = "Speaker A"
        self.presets = AsyncMock(return_value=[])
        self.inputs = AsyncMock(return_value=[])
        self.stop = AsyncMock(return_value="stop")
        self.close = AsyncMock()
        self._scenario = scenario
        self._started_at = 0.0

    async def play_url(self, url: str, timeout: float | None = None) -> str:
        """Play a track from its start."""
        self.played_urls.append(url)
        self._started_at = self._scenario.wall_time()
        return "stream"

    async def status(self) -> Status:
        """Return what the device reports now."""
        played = self._scenario.wall_time() - self._started_at
        playing = bool(self.played_urls) and played < self.track_length
        return Status(
            etag="",
            input_id=None,
            service="http" if playing else None,
            state="stream" if playing else "stop",
            shuffle=False,
            album=None,
            artist=None,
            name="Song" if playing else None,
            image=None,
            volume=20,
            volume_db=-40.0,
            mute=False,
            mute_volume=None,
            mute_volume_db=None,
            seconds=float(int(played)) if playing and played < self.track_length - 1 else 0.0,
            total_seconds=self.track_length if playing else None,
            can_seek=False,
            sleep=0,
            group_name=None,
            group_volume=None,
            indexing=False,
            stream_url=self.played_urls[-1] if playing else None,
        )


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """
    Boot a real server with fake player providers.

    :param tmp_path: Temporary directory for the server's storage.
    """
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        yield scenario
    finally:
        await scenario.close()


async def _register(scenario: Scenario) -> BluesoundPlayer:
    """Register a Bluesound player on the running server, without contacting it."""
    provider: Any = await scenario.add_provider("bluesound")
    protocol = BluesoundPlayer(
        provider, PROTOCOL_ID, DISCOVERY_INFO, "Speaker A", "192.168.1.61", 11000
    )
    protocol.sync_status = MagicMock(leader=None, followers=[])
    protocol._attr_needs_poll = False
    await scenario.mass.players.register(protocol)
    await scenario.settle()
    return protocol


async def _save(scenario: Scenario, values: dict[str, Any]) -> None:
    """Save settings of the registered player."""
    await scenario.mass.config.save_protocol_config(PROTOCOL_ID, values)
    await scenario.settle()


def _player() -> BluesoundPlayer:
    """Return a player whose device calls are mocked, playing nothing yet."""
    provider = MockProvider("bluesound", instance_id="bluesound_test")
    provider.mass.streams.base_url = BASE_URL
    player = BluesoundPlayer(
        provider,  # type: ignore[arg-type]
        PROTOCOL_ID,
        DISCOVERY_INFO,
        "Speaker A",
        "192.168.1.61",
        11000,
    )
    player.client = MagicMock(base_url="http://192.168.1.61:11000")
    player.client.play_url = AsyncMock(return_value="stream")
    player.client.sync_status = AsyncMock(
        return_value=MagicMock(leader=None, followers=[], volume=20, name="Speaker A")
    )
    player._get_bluesound_sources = AsyncMock(return_value=[])  # type: ignore[method-assign]
    return player


async def _play(player: BluesoundPlayer, url: str, duration: int = TRACK_LENGTH) -> None:
    """Hand the player a track of the queue, which resolves to the given url."""
    cast("Any", player.mass.streams).resolve_stream_url = AsyncMock(return_value=url)
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        duration=duration,
        queue_item_id="q1",
    )
    with patch.object(BluesoundPlayer, "update_state"):
        await player.play_media(media)
    # the short polls after a command have run out
    player.dynamic_poll_count = 0


async def _poll(player: BluesoundPlayer, state: str, seconds: float, url: str) -> PlaybackState:
    """Report one status of the device to the player, return the playback state it shows."""
    cast("Any", player.client).status = AsyncMock(
        return_value=MagicMock(
            state=state,
            seconds=seconds,
            stream_url=url,
            input_id=None,
            image=None,
            total_seconds=TRACK_LENGTH,
        )
    )
    with patch.object(BluesoundPlayer, "update_state"):
        await player.update_attributes()
    return player._attr_playback_state


async def test_a_new_player_plays_the_continuous_stream_in_flac(scenario: Scenario) -> None:
    """A player without settings plays its queue as one stream, in FLAC."""
    protocol = await _register(scenario)

    assert protocol.playback_methods == {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}
    assert protocol.playback_method == PlaybackMethod.CONTINUOUS
    assert protocol.output_codec == ContentType.FLAC


async def test_a_picked_track_by_track_is_kept(scenario: Scenario) -> None:
    """Track by track picked by the user is stored, and wins over the default."""
    protocol = await _register(scenario)

    await _save(scenario, {CONF_PLAYBACK_METHOD: PlaybackMethod.TRACK_BY_TRACK.value})

    stored = scenario.mass.config.get_protocol_value(PROTOCOL_ID, CONF_PLAYBACK_METHOD)
    assert stored == PlaybackMethod.TRACK_BY_TRACK.value
    assert protocol.playback_method == PlaybackMethod.TRACK_BY_TRACK


@pytest.mark.parametrize("crossfade", [False, True])
@pytest.mark.parametrize("sample_rate", [96000, 192000])
async def test_hires_flac_keeps_its_quality_in_the_continuous_stream(
    scenario: Scenario, sample_rate: int, crossfade: bool
) -> None:
    """With default settings a stream that starts with a hi-res track goes out in its format."""
    protocol = await _register(scenario)
    audio = scenario.mass.streams.audio
    streamdetails = StreamDetails(
        provider="test",
        item_id="1",
        audio_format=AudioFormat(
            content_type=ContentType.FLAC, sample_rate=sample_rate, bit_depth=24
        ),
        media_type=MediaType.TRACK,
        stream_type=StreamType.HTTP,
    )

    pcm_format = await audio.select_flow_pcm_format(
        protocol, streamdetails, crossfade_enabled=crossfade, dsp_stage=True
    )
    output_format = await audio.get_output_format(
        output_format_str=protocol.output_codec.value,
        player=protocol,
        content_sample_rate=pcm_format.sample_rate,
        content_bit_depth=pcm_format.bit_depth,
        media_type=MediaType.TRACK,
        source_bit_depth=24,
    )

    assert output_format.content_type == ContentType.FLAC
    assert (output_format.sample_rate, output_format.bit_depth) == (sample_rate, 24)


async def test_flac_is_offered_with_every_playback_method(scenario: Scenario) -> None:
    """FLAC can be picked with every playback method, and never goes out as HLS."""
    protocol = await _register(scenario)

    def disabled_levels() -> set[str]:
        entry = create_playback_quality_config_entry(protocol)
        return {str(option.value) for option in entry.options if option.disabled}

    for method in (PlaybackMethod.CONTINUOUS, PlaybackMethod.TRACK_BY_TRACK):
        await _save(scenario, {CONF_PLAYBACK_METHOD: method.value})
        assert disabled_levels() == set()
        assert Delivery.HLS not in protocol.deliveries_for(ContentType.FLAC)


async def test_a_stored_flac_choice_plays_flac_track_by_track(scenario: Scenario) -> None:
    """FLAC picked for the continuous stream stays FLAC once a track plays on its own."""
    protocol = await _register(scenario)
    await _save(
        scenario,
        {
            CONF_PLAYBACK_METHOD: PlaybackMethod.CONTINUOUS.value,
            CONF_PLAYBACK_QUALITY: Quality.LOSSLESS_COMPRESSED.value,
        },
    )
    continuous_codec = protocol.output_codec

    await _save(scenario, {CONF_PLAYBACK_METHOD: PlaybackMethod.TRACK_BY_TRACK.value})

    assert (continuous_codec, protocol.output_codec) == (ContentType.FLAC, ContentType.FLAC)
    assert protocol.live_sources_can_follow_playback_quality


async def test_a_wav_track_is_served_as_a_file(scenario: Scenario) -> None:
    """A track of the queue goes to the player as a file, which declares its exact length."""
    protocol = await _register(scenario)
    assert protocol.player is not None
    await _save(scenario, {CONF_PLAYBACK_QUALITY: Quality.LOSSLESS_UNCOMPRESSED.value})
    queue_item = QueueItem(
        queue_id=scenario.mass.player_queues.queue_id_for(protocol.player.player_id),
        queue_item_id="q1",
        name="Song",
        duration=TRACK_LENGTH,
    )
    # a track enqueued before its stream details are resolved
    queue_item.media_item = MagicMock(media_type=MediaType.TRACK)

    assert scenario.mass.streams.serves_as_file(protocol, queue_item, protocol.output_codec)


async def test_a_flac_track_is_served_as_a_stream(scenario: Scenario) -> None:
    """A track in FLAC goes to the player as a plain stream when it plays on its own."""
    protocol = await _register(scenario)
    assert protocol.player is not None
    await _save(scenario, {CONF_PLAYBACK_METHOD: PlaybackMethod.TRACK_BY_TRACK.value})
    queue_item = QueueItem(
        queue_id=scenario.mass.player_queues.queue_id_for(protocol.player.player_id),
        queue_item_id="q1",
        name="Song",
        duration=TRACK_LENGTH,
    )
    queue_item.media_item = MagicMock(media_type=MediaType.TRACK)

    assert protocol.output_codec == ContentType.FLAC
    assert scenario.mass.streams.item_delivery(protocol, queue_item) == Delivery.STREAM


@pytest.mark.parametrize("tail_state", ["stream", "connecting"])
async def test_a_flac_track_is_held_open_until_the_player_played_it_out(tail_state: str) -> None:
    """The stream of a track closes once the player reports the end of it, not before."""
    player = _player()
    await _play(player, FLAC_TRACK_URL)
    queue_item = MagicMock(queue_item_id="q1")
    queue_item.streamdetails.seconds_streamed = float(TRACK_LENGTH)
    queue_data = PlayerQueueData(
        queue=MagicMock(current_item=queue_item), items=[queue_item], session_id="session1"
    )
    # all audio is sent while the player still holds the last stretch of it
    position = TRACK_LENGTH - 15
    queue_data.queue.state = await _poll(player, "stream", position, FLAC_TRACK_URL)
    resp = MagicMock()

    async def _next_second(_seconds: float) -> None:
        nonlocal position
        resp.force_close.assert_not_called()
        position += 1
        queue_data.queue.state = await _poll(player, tail_state, position, FLAC_TRACK_URL)

    with patch(
        "music_assistant.controllers.streams.queue_stream_requests.asyncio.sleep", _next_second
    ):
        await QueueStreamRequests(MagicMock()).finish_item_stream(
            MagicMock(), resp, queue_data, queue_item, "session1", player
        )

    assert position == TRACK_LENGTH
    resp.force_close.assert_called_once_with()


async def test_a_track_is_polled_every_second_near_its_end() -> None:
    """The player is polled at the playback interval, and every second in the last stretch."""
    player = _player()
    await _play(player, TRACK_URL)

    await _poll(player, "stream", TRACK_LENGTH - PLAYBACK_POLL_INTERVAL - 1, TRACK_URL)
    assert player.poll_interval == PLAYBACK_POLL_INTERVAL
    await _poll(player, "stream", TRACK_LENGTH - PLAYBACK_POLL_INTERVAL + 1, TRACK_URL)
    assert player.poll_interval == END_OF_TRACK_POLL_INTERVAL


@pytest.mark.parametrize(
    ("last_position", "seconds_to_next_poll"),
    [
        (TRACK_LENGTH - 1, END_OF_TRACK_POLL_INTERVAL),
        (TRACK_LENGTH - PLAYBACK_POLL_INTERVAL - 1, PLAYBACK_POLL_INTERVAL),
    ],
)
async def test_a_position_dropped_at_the_end_of_a_track_runs_on(
    last_position: int, seconds_to_next_poll: int
) -> None:
    """A player that reports position 0 before its stop stays at the end of the track until then."""
    player = _player()
    await _play(player, FLAC_TRACK_URL)

    with patch("music_assistant.providers.bluesound.player.time.time") as clock:
        clock.return_value = 1000.0
        await _poll(player, "stream", last_position, FLAC_TRACK_URL)
        assert player.poll_interval == seconds_to_next_poll
        clock.return_value += seconds_to_next_poll

        assert await _poll(player, "stream", 0.0, FLAC_TRACK_URL) == PlaybackState.PLAYING
        assert player.corrected_elapsed_time == last_position + seconds_to_next_poll
        assert player.poll_interval == END_OF_TRACK_POLL_INTERVAL

        assert await _poll(player, "stop", 0.0, FLAC_TRACK_URL) == PlaybackState.IDLE
        assert player.corrected_elapsed_time == 0.0


async def test_a_track_restarted_on_the_device_shows_its_new_position() -> None:
    """A track that plays on after it reported position 0 shows the position it is at."""
    player = _player()
    await _play(player, FLAC_TRACK_URL)
    await _poll(player, "stream", TRACK_LENGTH - 2, FLAC_TRACK_URL)

    await _poll(player, "stream", 0.0, FLAC_TRACK_URL)
    assert player.elapsed_time == TRACK_LENGTH - 2
    await _poll(player, "stream", 1.0, FLAC_TRACK_URL)

    assert player.elapsed_time == 1.0
    assert player.poll_interval == PLAYBACK_POLL_INTERVAL


async def test_a_position_of_0_halfway_a_track_is_shown() -> None:
    """A track that is taken back to its start before its end shows so at once."""
    player = _player()
    await _play(player, FLAC_TRACK_URL)
    await _poll(player, "stream", TRACK_LENGTH / 2, FLAC_TRACK_URL)

    await _poll(player, "stream", 0.0, FLAC_TRACK_URL)

    assert player.elapsed_time == 0.0


async def test_a_short_track_stays_at_0_until_it_plays() -> None:
    """A track shorter than a playback poll shows position 0 while the player fills its buffer."""
    player = _player()
    await _play(player, FLAC_TRACK_URL, duration=PLAYBACK_POLL_INTERVAL - 1)

    with patch("music_assistant.providers.bluesound.player.time.time") as clock:
        clock.return_value = 1000.0
        await _poll(player, "stream", 0.0, FLAC_TRACK_URL)
        clock.return_value += END_OF_TRACK_POLL_INTERVAL
        await _poll(player, "stream", 0.0, FLAC_TRACK_URL)

        assert player.corrected_elapsed_time == 0.0


async def test_a_track_handed_over_near_the_end_of_another_starts_at_0() -> None:
    """A poll while the player starts another track shows the position of that one."""
    player = _player()
    await _play(player, TRACK_URL)
    await _poll(player, "stream", TRACK_LENGTH - 2, TRACK_URL)
    positions = []

    async def _poll_while_starting(url: str, **_kwargs: Any) -> str:
        await _poll(player, "stream", 0.0, url)
        positions.append(player.elapsed_time)
        return "stream"

    cast("Any", player.client).play_url = _poll_while_starting
    await _play(player, FLAC_TRACK_URL)

    assert positions == [0.0]


async def test_the_next_track_starts_after_a_position_dropped_at_the_end(
    scenario: Scenario,
) -> None:
    """The queue goes on when the player reports position 0 before it stops at the end."""
    protocol = await _register(scenario)
    assert protocol.player is not None
    player_id = protocol.player.player_id
    await _save(scenario, {CONF_PLAYBACK_METHOD: PlaybackMethod.TRACK_BY_TRACK.value})
    device = _BluosDevice(scenario)
    cast("Any", protocol).client = device
    protocol._attr_needs_poll = True
    await scenario.play(player_id, "test://track/0_0_0")
    add_next = scenario.mass.player_queues.play_media(
        player_id, "test://track/0_0_1", QueueOption.ADD
    )
    await (await scenario.command(add_next))
    queue = scenario.queue(player_id)
    assert queue is not None
    assert queue.current_index == 0
    assert len(device.played_urls) == 1

    # no audio is served in a scenario
    with patch.object(scenario.mass.streams, "served_to_end", return_value=True):
        await scenario.advance(device.track_length + 5)

    assert len(device.played_urls) == 2
    assert queue.current_index == 1
    assert queue.state == PlaybackState.PLAYING


async def test_a_faster_track_is_polled_every_second_near_the_end_of_its_stream() -> None:
    """At another speed the end of a track is where its stream ends, as the player counts it."""
    player = _player()
    speed = 1.5
    queue_item = MagicMock(extra_attributes={"playback_speed": speed})
    cast("Any", player.mass.player_queues).get_item = MagicMock(return_value=queue_item)
    cast("Any", player.mass.streams).resolve_stream_url = AsyncMock(return_value=TRACK_URL)
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        duration=TRACK_LENGTH,
        source_id="queue1",
        queue_item_id="q1",
    )
    with patch.object(BluesoundPlayer, "update_state"):
        await player.play_media(media)
    player.dynamic_poll_count = 0
    stream_length = TRACK_LENGTH / speed

    await _poll(player, "stream", stream_length - PLAYBACK_POLL_INTERVAL - 1, TRACK_URL)
    assert player.poll_interval == PLAYBACK_POLL_INTERVAL
    await _poll(player, "stream", stream_length - PLAYBACK_POLL_INTERVAL + 1, TRACK_URL)
    assert player.poll_interval == END_OF_TRACK_POLL_INTERVAL
    cast("Any", player.mass.player_queues).get_item.assert_called_with("queue1", "q1")


async def test_the_continuous_stream_keeps_the_playback_interval() -> None:
    """The continuous stream runs past the length of its first track at the playback interval."""
    player = _player()
    await _play(player, FLOW_URL)

    await _poll(player, "stream", TRACK_LENGTH - 1, FLOW_URL)

    assert player.poll_interval == PLAYBACK_POLL_INTERVAL


async def test_a_track_end_holds_the_playback_interval_in_seconds() -> None:
    """At one poll a second the tail of a track stays playing as long as two playback polls."""
    player = _player()
    await _play(player, TRACK_URL)
    await _poll(player, "stream", TRACK_LENGTH - 25, TRACK_URL)
    hold = MAX_CONNECTING_POLLS * PLAYBACK_POLL_INTERVAL

    with patch("music_assistant.providers.bluesound.player.time.time") as clock:
        states = []
        for second in range(hold + 1):
            clock.return_value = 1000.0 + second
            states.append(await _poll(player, "connecting", TRACK_LENGTH - 25, TRACK_URL))

    assert states[:-1] == [PlaybackState.PLAYING] * hold
    assert states[-1] == PlaybackState.IDLE


async def test_a_track_end_hold_ends_once_the_track_has_played() -> None:
    """The tail of a track no longer counts as playing once the whole track has played."""
    player = _player()
    await _play(player, TRACK_URL)
    await _poll(player, "stream", TRACK_LENGTH - 2, TRACK_URL)

    assert await _poll(player, "connecting", TRACK_LENGTH - 1, TRACK_URL) == PlaybackState.PLAYING
    assert await _poll(player, "connecting", TRACK_LENGTH, TRACK_URL) == PlaybackState.IDLE


async def test_the_continuous_stream_holds_for_two_polls() -> None:
    """On the continuous stream the hold stays two polls, also at the short polls after a command."""
    player = _player()
    await _play(player, FLOW_URL)
    await _poll(player, "stream", TRACK_LENGTH - 25, FLOW_URL)

    states = [
        await _poll(player, "connecting", TRACK_LENGTH - 25, FLOW_URL)
        for _ in range(MAX_CONNECTING_POLLS + 1)
    ]

    assert states == [PlaybackState.PLAYING] * MAX_CONNECTING_POLLS + [PlaybackState.IDLE]


def test_a_file_asked_for_again_starts_short_polls() -> None:
    """A resume or seek on the device shows its new position after a short poll."""
    player = _player()

    player.on_file_requested_again()

    assert player.poll_interval < END_OF_TRACK_POLL_INTERVAL
