"""Tests for the channel count a stream gets, and the formats that follow from it."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
from types import MethodType
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.dsp import DSPConfig
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
    StreamType,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import AudioFormat, UniqueList
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CONF_OUTPUT_CHANNELS,
    CONF_PREFERRED_OUTPUT_PROTOCOL,
    PlaybackMethod,
)
from music_assistant.controllers.players import PlayerController
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.passthrough import PassthroughFiles
from music_assistant.controllers.streams.stream_sources import read_stream_source_policy
from music_assistant.helpers.audio import two_channel_output_mode
from music_assistant.models.player_protocol import Delivery, PlayableFormat
from tests.common import MockProtocol, MockProvider, attach_mock, mock_player_mass
from tests.controllers.streams.route_rig import real_streams_controller
from tests.controllers.streams.test_audio_buffer import (
    _make_mass_for_get_buffer,
    _make_stream_details,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.models.player import Player

RATES = (44100, 48000)
# a player that plays every layout in its lossless codecs, and MP3 in stereo
WIDE = [
    PlayableFormat(ContentType.FLAC, RATES, (16, 24), channels=(2, 6, 8)),
    PlayableFormat(ContentType.WAV, RATES, (16, 24), channels=(2, 6, 8)),
    PlayableFormat(ContentType.MP3, RATES, (16,)),
]
STEREO = [PlayableFormat(ContentType.FLAC, RATES, (16, 24))]


class _Protocol(MockProtocol):
    """A protocol that plays the formats a test gives it."""

    formats: list[PlayableFormat]
    method = PlaybackMethod.TRACK_BY_TRACK

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return the playback method the test gave."""
        return self.method

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the formats the test gave."""
        return self.formats

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return that the formats hold the sample rates of the protocol."""
        return True


class _Rig:
    """A real audio side of the streams controller, with players a test attaches."""

    def __init__(self) -> None:
        """Set up without players and with nothing stored."""
        self.mass = mock_player_mass()
        self.stored: dict[str, str] = {}
        self.mass.config.get_protocol_value = MagicMock(
            side_effect=lambda protocol_id, key, default=None: (
                self.stored.get(protocol_id, default) if key == CONF_OUTPUT_CHANNELS else default
            )
        )
        # the players controller picks the output of a player for real
        self.preferred_output: dict[str, str] = {}
        self.mass.config.get_player_value = MagicMock(
            side_effect=lambda player_id, key, default=None: (
                self.preferred_output.get(player_id, default)
                if key == CONF_PREFERRED_OUTPUT_PROTOCOL
                else default
            )
        )
        for name in (
            "get_next_play_protocol",
            "get_fresh_start_protocol",
            "_select_best_output_protocol",
            "_get_grouped_output_protocol",
        ):
            setattr(
                self.mass.players,
                name,
                MethodType(getattr(PlayerController, name), self.mass.players),
            )
        self.audio: Any = object.__new__(StreamsAudio)
        self.audio.mass = self.mass
        self.audio.passthrough_files = PassthroughFiles(self.audio)
        self.mass.streams = real_streams_controller(self.mass, self.audio, {})
        self._providers: dict[str, MockProvider] = {}

    def protocol(
        self,
        protocol_id: str,
        formats: list[PlayableFormat],
        output_channels: str | None = None,
        *,
        domain: str = "test",
        player: Player | None = None,
        role: ProtocolRole = ProtocolRole.NATIVE,
        player_type: PlayerType = PlayerType.PLAYER,
        protocol_class: type[_Protocol] = _Protocol,
    ) -> _Protocol:
        """
        Attach a protocol that plays the given formats.

        :param protocol_id: The id of the protocol.
        :param formats: The formats it plays.
        :param output_channels: The output channels stored for it, None for nothing.
        :param domain: The domain of its provider.
        :param player: The player to attach it to, a new one by default.
        :param role: The role it attaches in.
        :param player_type: The type of player it reports.
        :param protocol_class: The class of the protocol.
        """
        provider = self._providers.setdefault(domain, MockProvider(domain, domain, self.mass))
        _, protocol = attach_mock(
            provider,
            protocol_id,
            role=role,
            player=player,
            player_type=player_type,
            protocol_class=protocol_class,
        )
        assert isinstance(protocol, protocol_class)
        protocol.formats = formats
        protocol._attr_supported_features.add(PlayerFeature.PLAY_MEDIA)
        if output_channels is not None:
            self.stored[protocol_id] = output_channels
        return protocol

    def queue_item(self, protocol: MockProtocol, media_type: MediaType) -> QueueItem:
        """Return an item of the given type on the queue of a protocol's player."""
        assert protocol.player is not None
        queue_id = self.mass.player_queues.queue_id_for(protocol.player.player_id)
        return QueueItem(
            queue_id=queue_id,
            queue_item_id="item",
            name="Item",
            duration=60,
            streamdetails=StreamDetails(
                provider="test",
                item_id="item",
                audio_format=AudioFormat(content_type=ContentType.MP3),
                media_type=media_type,
                stream_type=StreamType.HTTP,
                path="http://example.invalid/item.mp3",
            ),
        )


@pytest.fixture
def rig() -> _Rig:
    """Return a rig without players."""
    return _Rig()


@pytest.mark.parametrize(
    ("output_channels", "formats", "codec", "expected"),
    [
        ("5.1", WIDE, ContentType.FLAC, 6),
        ("7.1", WIDE, ContentType.WAV, 8),
        ("stereo", WIDE, ContentType.FLAC, 2),
        (None, WIDE, ContentType.FLAC, 2),
        # left, right and mono say how a stereo stream plays
        ("left", WIDE, ContentType.FLAC, 2),
        ("mono", WIDE, ContentType.FLAC, 2),
        # the codec the stream goes out in lists no 5.1
        ("5.1", WIDE, ContentType.MP3, 2),
        # a stored 5.1 on a player whose formats list no six channels
        ("5.1", STEREO, ContentType.FLAC, 2),
        # no stepping down: 7.1 is not 5.1 on a player that plays up to 5.1
        (
            "7.1",
            [PlayableFormat(ContentType.FLAC, RATES, (16,), channels=(2, 6))],
            ContentType.FLAC,
            2,
        ),
    ],
)
def test_the_stream_follows_the_setting_and_the_formats_of_its_codec(
    rig: _Rig,
    output_channels: str | None,
    formats: list[PlayableFormat],
    codec: ContentType,
    expected: int,
) -> None:
    """A stream is 5.1 or 7.1 only when the setting asks for it and the codec lists it."""
    player = rig.protocol("player", formats, output_channels)

    assert rig.audio.stream_channel_count(player, codec) == expected


@pytest.mark.parametrize(
    ("output_channels", "formats", "expected"),
    [
        ("5.1", WIDE, 6),
        ("7.1", WIDE, 8),
        ("stereo", WIDE, None),
        # music goes out in WAV by default, which lists no 5.1 here
        (
            "5.1",
            [
                PlayableFormat(ContentType.FLAC, RATES, (16, 24), channels=(2, 6, 8)),
                PlayableFormat(ContentType.WAV, RATES, (16, 24)),
            ],
            None,
        ),
        ("5.1", STEREO, None),
    ],
)
def test_a_protocol_plays_music_in_the_layout_of_its_setting_whoever_it_plays_with(
    rig: _Rig, output_channels: str, formats: list[PlayableFormat], expected: int | None
) -> None:
    """A protocol's layout follows its setting and the codec music goes out in, not its members."""
    protocol = rig.protocol("player", formats, output_channels)
    assert protocol.player is not None
    protocol.player._state = replace(
        protocol.player._state, group_members=UniqueList(["player", "member"])
    )

    assert protocol.layout_channel_count() == expected


def test_a_protocol_that_can_sync_players_gets_stereo_only_while_it_leads(rig: _Rig) -> None:
    """A protocol that syncs other players itself plays 5.1 alone, and stereo with members."""
    protocol = rig.protocol("player", WIDE, "5.1")
    protocol.supported_features.add(PlayerFeature.SET_MEMBERS)
    assert protocol.player is not None
    assert rig.audio.stream_channel_count(protocol, ContentType.FLAC) == 6

    alone = protocol.player._state
    protocol.player._state = replace(alone, group_members=UniqueList(["player", "member"]))

    assert rig.audio.stream_channel_count(protocol, ContentType.FLAC) == 2

    protocol.player._state = alone

    assert rig.audio.stream_channel_count(protocol, ContentType.FLAC) == 6


def test_a_group_gets_stereo(rig: _Rig) -> None:
    """The stream of a group player is stereo."""
    group = rig.protocol("group", WIDE, "5.1", player_type=PlayerType.GROUP)

    assert rig.audio.stream_channel_count(group, ContentType.FLAC) == 2


@pytest.mark.parametrize("state", [{"synced_to": "leader"}, {"active_group": "group"}])
def test_a_grouped_player_gets_stereo(rig: _Rig, state: dict[str, Any]) -> None:
    """A player that is synced to another one, or plays in a group, gets stereo."""
    protocol = rig.protocol("player", WIDE, "5.1")
    assert protocol.player is not None
    protocol.player._state = replace(protocol.player._state, **state)

    assert rig.audio.stream_channel_count(protocol, ContentType.FLAC) == 2


def test_the_protocol_that_renders_sets_the_layout_of_a_queue_item(rig: _Rig) -> None:
    """A queue item plays in the layout of the protocol that renders it, not the native one."""
    native = rig.protocol("native", STEREO, "stereo")
    assert native.player is not None
    audio_protocol = rig.protocol(
        "audio", WIDE, "5.1", domain="other", player=native.player, role=ProtocolRole.AUDIO
    )
    item = rig.queue_item(native, MediaType.TRACK)
    assert rig.audio.queue_item_channel_count(item) == 2

    # the output the player starts to play through, before it has played at all
    rig.preferred_output[native.player.player_id] = audio_protocol.protocol_id

    assert rig.audio.queue_item_channel_count(item) == 6


def test_a_playing_player_keeps_the_layout_of_its_output(rig: _Rig) -> None:
    """While a player plays, its items keep the layout of the output it plays through."""
    native = rig.protocol("native", STEREO, "stereo")
    assert native.player is not None
    audio_protocol = rig.protocol(
        "audio", WIDE, "5.1", domain="other", player=native.player, role=ProtocolRole.AUDIO
    )
    item = rig.queue_item(native, MediaType.TRACK)
    native.player.set_active_output_protocol(audio_protocol.protocol_id)
    # a player that does not play picks its output anew, whatever it played through last
    assert rig.audio.queue_item_channel_count(item) == 2

    audio_protocol._attr_playback_state = PlaybackState.PLAYING
    native.player.update_state(signal_event=False)

    assert native.player.playback_state == PlaybackState.PLAYING
    assert rig.audio.queue_item_channel_count(item) == 6


def test_a_player_with_only_an_audio_protocol_starts_in_the_layout_of_that_protocol(
    rig: _Rig,
) -> None:
    """An idle player without a protocol of its own plays in the layout of its audio protocol."""
    audio_protocol = rig.protocol("audio", WIDE, "5.1", role=ProtocolRole.AUDIO)
    assert audio_protocol.player is not None
    assert audio_protocol.player.resolve_output_protocol() is None

    item = rig.queue_item(audio_protocol, MediaType.TRACK)

    assert rig.audio.queue_item_channel_count(item) == 6


async def test_a_cold_start_on_an_audio_protocol_opens_a_wide_source_once(rig: _Rig) -> None:
    """The buffer made ahead of a first start is the one that plays, and the one analysed."""
    audio_protocol = rig.protocol("audio", WIDE, "5.1", role=ProtocolRole.AUDIO)
    player = audio_protocol.player
    assert player is not None
    item = rig.queue_item(audio_protocol, MediaType.TRACK)
    details = _make_stream_details(
        MediaType.TRACK, duration=4, allow_seek=True, queue_id=item.queue_id
    )
    details.audio_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=6
    )
    buffer_mass, start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    opened: list[int] = []

    async def source(
        _details: StreamDetails, pcm_format: AudioFormat, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        opened.append(pcm_format.channels)
        for _ in range(4):
            yield bytes(pcm_format.pcm_sample_size)

    buffer_mass.streams.audio.get_media_stream = source
    stream_channels = partial(rig.audio.queue_item_channel_count, item)

    prepared = await AudioBuffer.get_buffer(
        buffer_mass, details, wait_ready=True, reason="prepare", stream_channels=stream_channels
    )
    # the start picks the output of the player and makes it the active one
    _protocol, output = rig.mass.players._select_best_output_protocol(player)
    assert output is not None
    player.set_active_output_protocol(output.output_protocol_id)
    played = await AudioBuffer.get_buffer(
        buffer_mass, details, wait_ready=True, reason="stream", stream_channels=stream_channels
    )

    try:
        await asyncio.gather(*scheduled_tasks)
        assert played is prepared
        assert opened == [6]
        start_analysis.assert_awaited_once()
        (analysed, *_), _ = start_analysis.await_args_list[0]
        assert analysed is played
    finally:
        await prepared.clear()
        await played.clear()


def test_the_native_protocol_does_not_widen_a_stream_another_protocol_renders(rig: _Rig) -> None:
    """A 5.1 choice on the native protocol leaves a stereo audio protocol in stereo."""
    native = rig.protocol("native", WIDE, "5.1")
    assert native.player is not None
    audio_protocol = rig.protocol(
        "audio", STEREO, domain="other", player=native.player, role=ProtocolRole.AUDIO
    )
    item = rig.queue_item(native, MediaType.TRACK)
    assert rig.audio.queue_item_channel_count(item) == 6

    rig.preferred_output[native.player.player_id] = audio_protocol.protocol_id

    assert rig.audio.queue_item_channel_count(item) == 2


def test_a_protocol_that_rides_on_another_one_plays_its_setting(rig: _Rig) -> None:
    """A protocol that rides on another one follows the output channels of that protocol."""
    rig.protocol("underlying", STEREO, "5.1")
    riding = rig.protocol("riding", WIDE, "stereo", domain="other")
    assert rig.audio.stream_channel_count(riding, ContentType.FLAC) == 2

    riding._attr_underlying_protocol_id = "underlying"

    assert rig.audio.stream_channel_count(riding, ContentType.FLAC) == 6


def test_an_item_in_a_lossy_codec_plays_in_stereo(rig: _Rig) -> None:
    """A podcast episode that goes out as MP3 is stereo on a player that plays music in 5.1."""
    player = rig.protocol("player", WIDE, "5.1")
    episode = rig.queue_item(player, MediaType.PODCAST_EPISODE)
    rig.mass.player_queues.queue_data_or_none = MagicMock(return_value=None)
    rig.mass.player_queues.get_item = MagicMock(return_value=episode)

    assert rig.audio.queue_item_channel_count(rig.queue_item(player, MediaType.TRACK)) == 6
    assert rig.audio.queue_item_channel_count(episode) == 2

    # in a flow stream the episode goes out in the codec of that stream
    player.method = PlaybackMethod.CONTINUOUS

    assert rig.audio.queue_item_channel_count(episode) == 6


def test_an_item_of_a_queue_without_a_player_plays_in_stereo(rig: _Rig) -> None:
    """A queue item whose player is gone gets a stereo stream."""
    player = rig.protocol("player", WIDE, "5.1")
    item = rig.queue_item(player, MediaType.TRACK)
    item.queue_id = "mq_unknown"

    assert rig.audio.queue_item_channel_count(item) == 2


# -- the most channels a track can play in, without a queue item --

# music in stereo, 5.1 in Dolby Digital Plus only, handed over as HLS
SOUNDBAR = [
    *STEREO,
    PlayableFormat(ContentType.EAC3, (48000,), (16,), (Delivery.HLS,), channels=(2, 6)),
]
# the same, with no way to hand over an item in that codec with its length
SOUNDBAR_STREAM_ONLY = [
    *STEREO,
    PlayableFormat(ContentType.EAC3, (48000,), (16,), (Delivery.STREAM,), channels=(2, 6)),
]


@pytest.mark.parametrize(
    ("formats", "output_channels", "method", "expected"),
    [
        (WIDE, "5.1", PlaybackMethod.TRACK_BY_TRACK, 6),
        (WIDE, "7.1", PlaybackMethod.CONTINUOUS, 8),
        (WIDE, "stereo", PlaybackMethod.TRACK_BY_TRACK, 2),
        (STEREO, "5.1", PlaybackMethod.TRACK_BY_TRACK, 2),
        (SOUNDBAR, "5.1", PlaybackMethod.TRACK_BY_TRACK, 6),
        (SOUNDBAR, "stereo", PlaybackMethod.TRACK_BY_TRACK, 2),
        (SOUNDBAR, "5.1", PlaybackMethod.CONTINUOUS, 2),
        (SOUNDBAR_STREAM_ONLY, "5.1", PlaybackMethod.TRACK_BY_TRACK, 2),
    ],
    ids=[
        "5.1",
        "7.1 in one stream",
        "set to stereo",
        "no format with the layout",
        "5.1 in another codec",
        "5.1 in another codec, set to stereo",
        "5.1 in another codec, which one stream for the queue never takes",
        "5.1 in another codec that only goes out as a stream",
    ],
)
def test_the_sources_of_a_queue_are_ranked_for_what_its_player_plays(
    rig: _Rig,
    formats: list[PlayableFormat],
    output_channels: str,
    method: PlaybackMethod,
    expected: int,
) -> None:
    """A queue ranks for surround when a track can play on its player in more than two channels."""
    player = rig.protocol("player", formats, output_channels)
    player.method = method

    _assert_queue_plays(rig, _queue_id(rig, player), expected)


@pytest.mark.parametrize("formats", [WIDE, SOUNDBAR], ids=["wide", "soundbar"])
def test_the_sources_of_a_queue_are_ranked_for_stereo_on_a_group(
    rig: _Rig, formats: list[PlayableFormat]
) -> None:
    """A group player, and a player that leads others, rank for the stereo stream they get."""
    group = rig.protocol("group", formats, "5.1", player_type=PlayerType.GROUP)
    leader = rig.protocol("leader", formats, "5.1", domain="other")
    assert leader.player is not None
    _assert_queue_plays(rig, _queue_id(rig, leader), 6)

    leader.player._state = replace(
        leader.player._state, group_members=UniqueList(["leader", "member"])
    )

    _assert_queue_plays(rig, _queue_id(rig, leader), 2)
    _assert_queue_plays(rig, _queue_id(rig, group), 2)


def test_the_sources_of_a_queue_without_a_player_are_ranked_for_stereo(rig: _Rig) -> None:
    """A queue whose player is gone ranks for stereo."""
    _assert_queue_plays(rig, "mq_unknown", 2)


def _queue_id(rig: _Rig, protocol: MockProtocol) -> str:
    """Return the id of the queue of a protocol's player."""
    assert protocol.player is not None
    return str(rig.mass.player_queues.queue_id_for(protocol.player.player_id))


def _assert_queue_plays(rig: _Rig, queue_id: str, channels: int) -> None:
    """Assert the most channels a queue plays a track in, and the ranking that follows."""
    rig.mass.streams.get_config_value = MagicMock(return_value="")
    assert rig.audio.queue_channel_count(queue_id) == channels
    assert read_stream_source_policy(rig.mass, queue_id).surround is (channels > 2)


# -- the formats that follow --

# a player that plays 5.1 in 48 kHz and 16 bit only, and stereo up to 96 kHz and 24 bit
ONE_WIDE_ENTRY = [
    PlayableFormat(ContentType.FLAC, (48000,), (16,), channels=(6,)),
    PlayableFormat(ContentType.FLAC, (44100, 48000, 96000), (16, 24)),
]


def _hi_res_details(channels: int = 6) -> StreamDetails:
    return StreamDetails(
        provider="test",
        item_id="item",
        audio_format=AudioFormat(
            content_type=ContentType.FLAC, sample_rate=96000, bit_depth=24, channels=channels
        ),
        media_type=MediaType.TRACK,
        stream_type=StreamType.HTTP,
        path="http://example.invalid/item.flac",
    )


@pytest.mark.parametrize(
    ("output_channels", "expected"), [("5.1", (48000, 16, 6)), ("stereo", (96000, 24, 2))]
)
async def test_a_wide_stream_takes_its_rate_and_depth_from_a_format_that_lists_it(
    rig: _Rig, output_channels: str, expected: tuple[int, int, int]
) -> None:
    """The sample rate and bit depth of a 5.1 stream come from a format that lists 5.1."""
    player = rig.protocol("player", ONE_WIDE_ENTRY, output_channels)
    rig.audio.needs_normalization_headroom = MagicMock(return_value=False)
    rig.audio.dsp_may_process = MagicMock(return_value=False)
    # nothing processes the audio, so its PCM keeps the depth of the source
    rig.audio._resolve_player_dsp_config = MagicMock(return_value=DSPConfig(enabled=False))
    rig.audio._room_correction_plays = MagicMock(return_value=False)
    details = _hi_res_details()
    details.volume_normalization_mode = VolumeNormalizationMode.DISABLED

    pcm_format = await rig.audio.select_pcm_format(player, details, crossfade_enabled=False)
    output_format = rig.audio.item_output_format(ContentType.FLAC, player, details)

    assert (pcm_format.sample_rate, pcm_format.channels) == (expected[0], expected[2])
    assert (pcm_format.content_type, pcm_format.bit_depth) == (ContentType.PCM_S24LE, 24)
    assert (
        output_format.sample_rate,
        output_format.bit_depth,
        output_format.channels,
    ) == expected


# a player that plays stereo up to 48 kHz, and 96 kHz in 5.1 only
HI_RES_IN_5_1_ONLY = [
    PlayableFormat(ContentType.FLAC, (44100, 48000), (16, 24)),
    PlayableFormat(ContentType.FLAC, (96000,), (24,), channels=(6,)),
]


def test_the_sample_rates_of_a_player_are_those_of_the_formats_that_list_the_channels(
    rig: _Rig,
) -> None:
    """The pairs a player plays are those of two channels, or of the channel count asked for."""
    player = rig.protocol("player", HI_RES_IN_5_1_ONLY)

    stereo = [(44100, 16), (44100, 24), (48000, 16), (48000, 24)]
    assert player.get_supported_sample_rates() == stereo
    assert player.get_supported_sample_rates(ContentType.FLAC) == stereo
    assert player.get_supported_sample_rates(ContentType.FLAC, 6) == [(96000, 24)]


@pytest.mark.parametrize(
    ("output_channels", "expected"), [("stereo", (48000, 24, 2)), ("5.1", (96000, 24, 6))]
)
async def test_a_stereo_stream_takes_its_rate_from_a_format_that_lists_two_channels(
    rig: _Rig, output_channels: str, expected: tuple[int, int, int]
) -> None:
    """A stereo stream stays out of the sample rates a player only plays in 5.1."""
    player = rig.protocol("player", HI_RES_IN_5_1_ONLY, output_channels)
    rig.audio.needs_normalization_headroom = MagicMock(return_value=False)
    rig.audio.dsp_may_process = MagicMock(return_value=False)
    details = _hi_res_details()

    pcm_format = await rig.audio.select_pcm_format(player, details, crossfade_enabled=False)
    flow_format = await rig.audio.select_flow_pcm_format(player, details)
    output_format = rig.audio.item_output_format(ContentType.FLAC, player, details)

    assert (pcm_format.sample_rate, pcm_format.channels) == (expected[0], expected[2])
    assert (flow_format.sample_rate, flow_format.channels) == (expected[0], expected[2])
    assert (
        output_format.sample_rate,
        output_format.bit_depth,
        output_format.channels,
    ) == expected


@pytest.mark.parametrize("source_channels", [1, 2, 6, 8])
@pytest.mark.parametrize("crossfade", [False, True])
async def test_every_item_of_a_wide_stream_is_read_in_its_layout(
    rig: _Rig, source_channels: int, crossfade: bool
) -> None:
    """The PCM of every item of a 5.1 stream has six channels, whatever its source holds."""
    player = rig.protocol("player", WIDE, "5.1")
    rig.audio.needs_normalization_headroom = MagicMock(return_value=False)
    rig.audio.dsp_may_process = MagicMock(return_value=False)

    pcm_format = await rig.audio.select_pcm_format(
        player, _hi_res_details(source_channels), crossfade_enabled=crossfade
    )

    assert pcm_format.channels == 6
    assert "channels=6" in pcm_format.output_format_str


async def test_an_item_follows_the_codec_its_stream_goes_out_in(rig: _Rig) -> None:
    """The PCM of an item is stereo when its stream goes out in a codec without 5.1."""
    player = rig.protocol("player", WIDE, "5.1")
    rig.audio.needs_normalization_headroom = MagicMock(return_value=False)
    rig.audio.dsp_may_process = MagicMock(return_value=False)

    pcm_format = await rig.audio.select_pcm_format(
        player, _hi_res_details(), crossfade_enabled=False, output_codec=ContentType.MP3
    )

    assert pcm_format.channels == 2


async def test_a_flow_stream_plays_in_the_layout_of_its_one_player(rig: _Rig) -> None:
    """A flow stream is 5.1 for one player that plays it, and stereo for more than one."""
    player = rig.protocol("player", ONE_WIDE_ENTRY, "5.1")
    other = rig.protocol("other", WIDE, "5.1", domain="other")
    rig.audio.needs_normalization_headroom = MagicMock(return_value=False)
    rig.audio.dsp_may_process = MagicMock(return_value=False)
    rig.audio._pick_pcm_bit_depth = MagicMock(return_value=(ContentType.PCM_S32LE, 32))

    alone = await rig.audio.select_flow_pcm_format(player, _hi_res_details())
    shared = await rig.audio.select_flow_pcm_format(
        player, _hi_res_details(), output_players=(player, other)
    )

    assert (alone.sample_rate, alone.channels) == (48000, 6)
    assert (shared.sample_rate, shared.channels) == (48000, 2)


@pytest.mark.parametrize(
    ("output_channels", "channels"),
    [("stereo", 2), ("left", 1), ("right", 1), ("mono", 1), ("5.1", 2), ("7.1", 2)],
)
def test_a_wide_choice_plays_a_stereo_stream_as_stereo(
    rig: _Rig, output_channels: str, channels: int
) -> None:
    """On a player without 5.1 or 7.1 a stored 5.1 or 7.1 gives a stereo output, not one channel."""
    player = rig.protocol("player", STEREO, output_channels)

    output_format = rig.audio.item_output_format(ContentType.FLAC, player, _hi_res_details(2))

    assert output_format.channels == channels
    assert two_channel_output_mode(rig.audio.get_output_channels(player, "player")) == (
        "stereo" if channels == 2 else output_channels
    )
