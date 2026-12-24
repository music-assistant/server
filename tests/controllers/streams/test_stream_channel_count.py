"""Tests for the channel count a stream gets, and the formats that follow from it."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
    StreamType,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_OUTPUT_CHANNELS, PlaybackMethod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.audio import two_channel_output_mode
from music_assistant.models.player_protocol import PlayableFormat
from tests.common import MockProtocol, MockProvider, attach_mock, mock_player_mass
from tests.controllers.streams.route_rig import real_streams_controller

if TYPE_CHECKING:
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
        self.audio: Any = object.__new__(StreamsAudio)
        self.audio.mass = self.mass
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
        """
        provider = self._providers.setdefault(domain, MockProvider(domain, domain, self.mass))
        _, protocol = attach_mock(
            provider,
            protocol_id,
            role=role,
            player=player,
            player_type=player_type,
            protocol_class=_Protocol,
        )
        assert isinstance(protocol, _Protocol)
        protocol.formats = formats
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


def test_a_protocol_that_syncs_players_gets_stereo(rig: _Rig) -> None:
    """A protocol that syncs other players itself plays stereo, alone as well."""
    player = rig.protocol("player", WIDE, "5.1")
    assert rig.audio.stream_channel_count(player, ContentType.FLAC) == 6

    player.supported_features.add(PlayerFeature.SET_MEMBERS)

    assert rig.audio.stream_channel_count(player, ContentType.FLAC) == 2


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

    native.player._active_output_protocol = audio_protocol.protocol_id

    assert rig.audio.queue_item_channel_count(item) == 6


def test_the_native_protocol_does_not_widen_a_stream_another_protocol_renders(rig: _Rig) -> None:
    """A 5.1 choice on the native protocol leaves a stereo audio protocol in stereo."""
    native = rig.protocol("native", WIDE, "5.1")
    assert native.player is not None
    audio_protocol = rig.protocol(
        "audio", STEREO, domain="other", player=native.player, role=ProtocolRole.AUDIO
    )
    item = rig.queue_item(native, MediaType.TRACK)
    assert rig.audio.queue_item_channel_count(item) == 6

    native.player._active_output_protocol = audio_protocol.protocol_id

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
    details = _hi_res_details()

    pcm_format = await rig.audio.select_pcm_format(player, details, crossfade_enabled=False)
    output_format = rig.audio.item_output_format(ContentType.FLAC, player, details)

    assert (pcm_format.sample_rate, pcm_format.channels) == (expected[0], expected[2])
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
