"""A Sendspin player sounds one channel so the channel order can be checked by ear."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from aiosendspin.models import AudioCodec
from aiosendspin.models.player import SupportedAudioFormat
from aiosendspin.server.roles.player.v1 import PlayerPersistentState, PlayerV1Role
from music_assistant_models.enums import ContentType, PlaybackState

from music_assistant.constants import (
    CONF_CHANNEL_ORDER,
    CONF_PLAYBACK_QUALITY,
    CONF_SURROUND_OUTPUT,
)
from music_assistant.providers.sendspin.player import SendspinPlayer

FLAC_48_6 = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=6, sample_rate=48000, bit_depth=16)
FLAC_48_8 = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=8, sample_rate=48000, bit_depth=16)
FLAC_44_4 = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=4, sample_rate=44100, bit_depth=24)
OPUS_48_2 = SupportedAudioFormat(codec=AudioCodec.OPUS, channels=2, sample_rate=48000, bit_depth=16)


class _Stream:
    """Record the PCM a tone hands to the group stream."""

    def __init__(self) -> None:
        self.pcm = b""
        self.channels = 0
        self.sample_rate = 0

    def prepare_audio(self, pcm: bytes, audio_format: object, **_kwargs: object) -> None:
        self.pcm = pcm
        self.channels = audio_format.channels  # type: ignore[attr-defined]
        self.sample_rate = audio_format.sample_rate  # type: ignore[attr-defined]

    async def commit_audio(self) -> int:
        return 0

    async def sleep_to_limit_buffer(self, _limit: int) -> None:
        return None


def _samples(pcm: bytes, channels: int, index: int, sample_bytes: int) -> list[int]:
    frames = len(pcm) // (channels * sample_bytes)
    out: list[int] = []
    for frame in range(frames):
        start = frame * channels * sample_bytes + index * sample_bytes
        out.append(int.from_bytes(pcm[start : start + sample_bytes], "little", signed=True))
    return out


def _player(
    formats: list[SupportedAudioFormat], values: dict[str, str]
) -> tuple[SendspinPlayer, _Stream]:
    """Build a player whose group records a tone instead of sending it."""
    client = MagicMock(client_id="client-1")
    client.info.player_support.supported_formats = formats
    client.group.has_active_stream = False
    client.is_connected = True
    client.get_or_create_role_state.return_value = PlayerPersistentState()
    role = PlayerV1Role(client)
    role._ensure_preferred_format()
    client.roles_by_family.return_value = [role]
    stream = _Stream()
    client.group.start_stream.return_value = stream
    client.group.stop = AsyncMock(return_value=True)

    player = SendspinPlayer.__new__(SendspinPlayer)
    player._protocol_id = "client-1"
    # a sync leader lists its own id, so a solo player has one member
    player._attr_group_members = ["client-1"]
    player._attr_playback_state = PlaybackState.IDLE
    player.api = client
    player.logger = MagicMock()
    player.mass = MagicMock()
    player.mass.config.get_protocol_value.side_effect = lambda _protocol_id, key, default=None: (
        values.get(key, default)
    )
    player._channel_tone_guard = asyncio.Lock()
    player._apply_preferred_format = AsyncMock()  # type: ignore[method-assign]
    return player, stream


def test_stored_seven_one_plays_five_one_when_the_client_offers_six() -> None:
    """
    A stored 7.1 on a client that offers six channels plays 5.1.

    Eight is the comfortable match. Six sits between stereo and eight, and that
    is the count the session format asks the client for on the next start.
    """
    player, _stream = _player(
        [FLAC_48_6],
        {CONF_SURROUND_OUTPUT: "7.1", CONF_PLAYBACK_QUALITY: None},
    )
    assert player.surround_session_channels() == 6
    player._attr_group_members = ["client-1", "client-2"]
    assert player.surround_session_channels() == 6
    wide, _stream = _player(
        [FLAC_48_6, FLAC_48_8],
        {CONF_SURROUND_OUTPUT: "7.1", CONF_PLAYBACK_QUALITY: None},
    )
    assert wide.surround_session_channels() == 8


async def test_a_stored_seven_one_tone_sounds_the_five_one_layout() -> None:
    """
    A stored 7.1 on a client that offers six channels sounds a 5.1 tone.

    Eight is the comfortable match. Six sits between stereo and eight, and that
    is the width the front-left button sends on the next press.
    """
    player, stream = _player(
        [FLAC_48_6],
        {CONF_SURROUND_OUTPUT: "7.1", CONF_CHANNEL_ORDER: "flac"},
    )

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_FL")

    assert result is not None
    assert result.translation_key == "tone_played"
    assert stream.channels == 6
    assert any(sample != 0 for sample in _samples(stream.pcm, 6, 0, 2))
    player._apply_preferred_format.assert_awaited()


def test_a_stereo_client_still_lists_two_channels() -> None:
    """A client that offers stereo keeps the stereo channel list after the handshake."""
    player, _stream = _player(
        [SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=48000, bit_depth=16)],
        {CONF_SURROUND_OUTPUT: "off"},
    )
    assert all(playable.channels == (2,) for playable in player.playable_formats)


def test_a_surround_client_lists_the_channel_counts_it_offers() -> None:
    """
    Six-channel FLAC is listed beside stereo.

    Four sits between stereo and six. A mono format is not a layout the server
    stores, so a client that also offers mono still lists stereo and 5.1.
    """
    player, _stream = _player(
        [
            SupportedAudioFormat(
                codec=AudioCodec.FLAC, channels=2, sample_rate=48000, bit_depth=16
            ),
            FLAC_48_6,
            SupportedAudioFormat(
                codec=AudioCodec.FLAC, channels=1, sample_rate=48000, bit_depth=16
            ),
        ],
        {CONF_SURROUND_OUTPUT: "5.1"},
    )
    flac = next(
        playable for playable in player.playable_formats if playable.codec == ContentType.FLAC
    )
    assert flac.channels == (2, 6)


async def test_a_centre_tone_is_sent_on_the_alsa_wire() -> None:
    """The centre button sounds the wire the ALSA pan gives that channel."""
    player, stream = _player(
        [FLAC_48_6],
        {CONF_SURROUND_OUTPUT: "5.1", CONF_CHANNEL_ORDER: "alsa", CONF_PLAYBACK_QUALITY: None},
    )

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_FC")

    assert result is not None
    assert result.translation_key == "tone_played"
    assert stream.channels == 6
    centre = _samples(stream.pcm, 6, 2, 2)
    wire = _samples(stream.pcm, 6, 4, 2)
    assert centre == [0] * len(centre)
    assert any(sample != 0 for sample in wire)
    player.api.group.stop.assert_awaited()
    player._apply_preferred_format.assert_awaited()


async def test_a_flac_order_centre_tone_stays_on_the_file_channel() -> None:
    """FLAC order leaves the centre where the file puts it, on channel 2."""
    player, stream = _player(
        [FLAC_48_6],
        {CONF_SURROUND_OUTPUT: "5.1", CONF_CHANNEL_ORDER: "flac"},
    )

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_FC")

    assert result is not None
    assert result.translation_key == "tone_played"
    centre = _samples(stream.pcm, 6, 2, 2)
    alsa_wire = _samples(stream.pcm, 6, 4, 2)
    assert any(sample != 0 for sample in centre)
    assert alsa_wire == [0] * len(alsa_wire)


async def test_a_compressed_quality_still_sounds_the_surround_tone() -> None:
    """
    Opus keeps a session at two channels. The tone still uses the saved 5.1 layout.

    That quality sits between a stereo player and a lossless surround session.
    """
    player, stream = _player(
        [FLAC_48_6, OPUS_48_2],
        {
            CONF_SURROUND_OUTPUT: "5.1",
            CONF_CHANNEL_ORDER: "alsa",
            CONF_PLAYBACK_QUALITY: "compressed",
        },
    )

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_FC")

    assert result is not None
    assert result.translation_key == "tone_played"
    assert stream.channels == 6
    assert any(sample != 0 for sample in _samples(stream.pcm, 6, 4, 2))
    player._apply_preferred_format.assert_awaited()


async def test_a_subwoofer_tone_is_the_low_burst_on_the_alsa_wire() -> None:
    """
    The subwoofer button plays 60 Hz, on the ALSA wire that channel uses.

    ALSA 5.1 puts the subwoofer on wire 5. The file channel is 3.
    """
    player, stream = _player(
        [FLAC_48_6],
        {CONF_SURROUND_OUTPUT: "5.1", CONF_CHANNEL_ORDER: "alsa"},
    )

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_LFE")

    assert result is not None
    assert result.translation_key == "tone_played"
    bass = _samples(stream.pcm, 6, 5, 2)
    file_channel = _samples(stream.pcm, 6, 3, 2)
    assert file_channel == [0] * len(file_channel)
    period = round(48000 / 60)
    first = bass[period : period + period]
    second = bass[period + period : period + 2 * period]
    same = sum(left * right for left, right in zip(first, second, strict=True))
    assert same > 0.9 * sum(sample * sample for sample in first)


async def test_a_side_left_tone_stays_on_the_seven_one_wire() -> None:
    """Eight channels are the width above 5.1. ALSA leaves the side pair where the file puts it."""
    player, stream = _player(
        [FLAC_48_8],
        {CONF_SURROUND_OUTPUT: "7.1", CONF_CHANNEL_ORDER: "alsa"},
    )

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_SL")

    assert result is not None
    assert result.translation_key == "tone_played"
    assert stream.channels == 8
    side_left = _samples(stream.pcm, 8, 6, 2)
    back_left = _samples(stream.pcm, 8, 4, 2)
    assert any(sample != 0 for sample in side_left)
    assert back_left == [0] * len(back_left)


async def test_a_quad_back_left_tone_stays_on_its_file_channel() -> None:
    """
    Four channels are the width between stereo and 5.1, and ALSA does not move them.

    The client that only offers 44.1 kHz is sent that rate.
    """
    player, stream = _player(
        [FLAC_44_4],
        {CONF_SURROUND_OUTPUT: "4.0", CONF_CHANNEL_ORDER: "alsa"},
    )

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_BL")

    assert result is not None
    assert result.translation_key == "tone_played"
    assert stream.sample_rate == 44100
    assert stream.channels == 4
    # 24-bit samples
    back_left = _samples(stream.pcm, 4, 2, 3)
    front_left = _samples(stream.pcm, 4, 0, 3)
    assert any(sample != 0 for sample in back_left)
    assert front_left == [0] * len(front_left)


async def test_a_tone_is_refused_while_the_player_is_playing() -> None:
    """A tone does not take the stream away from the item that is playing."""
    player, _stream = _player([FLAC_48_6], {CONF_SURROUND_OUTPUT: "5.1"})
    player._attr_playback_state = PlaybackState.PLAYING

    result = await player.handle_config_action("play_channel_tone_FL")

    assert result is not None
    assert result.translation_key == "tone_busy"
    player.api.group.start_stream.assert_not_called()


async def test_a_tone_is_refused_while_the_group_already_has_a_stream() -> None:
    """An idle player whose group is still streaming does not start a second stream."""
    player, _stream = _player([FLAC_48_6], {CONF_SURROUND_OUTPUT: "5.1"})
    player.api.group.has_active_stream = True

    result = await player.handle_config_action("play_channel_tone_FL")

    assert result is not None
    assert result.translation_key == "tone_busy"
    player.api.group.start_stream.assert_not_called()


async def test_a_grouped_player_still_sounds_a_surround_tone() -> None:
    """
    A grouped 5.1 player still sounds the centre channel.

    Stereo is the width a group used to be forced to. Six is the layout this
    player is set to, and the centre tone is what the next press plays.
    """
    player, stream = _player([FLAC_48_6], {CONF_SURROUND_OUTPUT: "5.1"})
    player._attr_group_members = ["client-1", "client-2"]

    with patch("music_assistant.providers.sendspin.player.asyncio.sleep", new=AsyncMock()):
        result = await player.handle_config_action("play_channel_tone_FC")

    assert result is not None
    assert result.translation_key == "tone_played"
    assert stream.channels == 6
    assert player.surround_session_channels() == 6
