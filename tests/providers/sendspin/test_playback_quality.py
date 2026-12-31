"""Tests for the playback quality setting of a Sendspin player, which picks the codec it plays."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiosendspin.models import AudioCodec
from aiosendspin.models.core import ClientStatePayload
from aiosendspin.models.player import PlayerStatePayload, SupportedAudioFormat
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from music_assistant_models.enums import ContentType

from music_assistant.constants import CONF_PLAYBACK_QUALITY, PlaybackQuality
from music_assistant.providers.airplay.bridge_role import AirPlayBridgeRole
from music_assistant.providers.sendspin.bridge_role import BridgePlayerRole
from music_assistant.providers.sendspin.player import SendspinBasePlayer
from music_assistant.providers.squeezelite.bridge_role import SlimprotoBridgeRole
from tests.providers.sendspin.test_session_sample_rate import (
    FLAC_44K,
    FLAC_48K,
    FLAC_96K,
    OPUS_48K,
    PLAYER_ID,
    _player,
)

if TYPE_CHECKING:
    from aiosendspin.server.roles.player.v1 import PlayerV1Role

PCM_48K = SupportedAudioFormat(codec=AudioCodec.PCM, channels=2, sample_rate=48000, bit_depth=16)
PCM_44K = SupportedAudioFormat(codec=AudioCodec.PCM, channels=2, sample_rate=44100, bit_depth=24)
# a client that prefers FLAC at 48 kHz and offers every codec
ALL_CODECS = [FLAC_48K, FLAC_44K, FLAC_96K, PCM_48K, PCM_44K, OPUS_48K]


@pytest.mark.parametrize(
    ("formats", "codecs", "default"),
    [
        # a bridge offers uncompressed audio only
        (
            [PCM_48K],
            {PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.PCM},
            PlaybackQuality.LOSSLESS_UNCOMPRESSED,
        ),
        (
            [FLAC_48K, PCM_48K],
            {
                PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
                PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.PCM,
            },
            PlaybackQuality.LOSSLESS_COMPRESSED,
        ),
        (
            [OPUS_48K, FLAC_48K, FLAC_44K],
            {
                PlaybackQuality.COMPRESSED: ContentType.OPUS,
                PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
            },
            PlaybackQuality.COMPRESSED,
        ),
        (
            ALL_CODECS,
            {
                PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
                PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.PCM,
                PlaybackQuality.COMPRESSED: ContentType.OPUS,
            },
            PlaybackQuality.LOSSLESS_COMPRESSED,
        ),
    ],
)
def test_levels_are_the_codecs_the_client_offers(
    formats: list[SupportedAudioFormat],
    codecs: dict[PlaybackQuality, ContentType],
    default: PlaybackQuality,
) -> None:
    """Each codec the client offers is a level, the level of its first format the default."""
    player, _ = _player(formats)

    assert player.playback_quality_codecs == codecs
    assert player.default_playback_quality == default
    assert player.output_codec == codecs[default]


async def test_entry_lists_the_levels_the_client_offers() -> None:
    """The levels of codecs the client lacks are disabled, and a change needs no restart."""
    player, _ = _player([OPUS_48K, FLAC_48K])

    with patch.object(SendspinBasePlayer, "get_config_entries", AsyncMock(return_value=[])):
        entries = {entry.key: entry for entry in await player.get_config_entries()}

    quality = entries[CONF_PLAYBACK_QUALITY]
    assert [(option.value, option.disabled) for option in quality.options] == [
        ("lossless_uncompressed", True),
        ("lossless_compressed", False),
        ("compressed", False),
    ]
    assert quality.default_value == "compressed"
    assert quality.requires_reload is False
    # the session follows the rate of what it plays, without a sample rate setting
    assert "flow_mode_sample_rate" not in entries


@pytest.mark.parametrize(
    ("role_class", "underlying_id", "expected"),
    [
        # a client of its own, and one that rides on Cast with its own player role
        (None, None, PLAYER_ID),
        (None, "cast_1", PLAYER_ID),
        # a bridge that sends its audio on in a format of its own
        (BridgePlayerRole, "cast_1", PLAYER_ID),
        (SlimprotoBridgeRole, "slim_1", "slim_1"),
        (AirPlayBridgeRole, "ap_1", "ap_1"),
        # not known yet what it rides on
        (SlimprotoBridgeRole, None, PLAYER_ID),
    ],
)
def test_the_protocol_that_decides_the_quality(
    role_class: type[BridgePlayerRole] | None, underlying_id: str | None, expected: str
) -> None:
    """Only a bridge that follows the quality of the protocol it rides on names that one."""
    player, _ = _player([PCM_48K])
    if role_class is not None:
        cast("MagicMock", player.api).roles_by_family.return_value = [role_class(client=player.api)]
    player._attr_underlying_protocol_id = underlying_id

    assert player.playback_quality_protocol_id == expected


async def test_no_levels_while_the_formats_of_the_client_are_unknown() -> None:
    """A client without a player role has no levels, so the setting is not offered."""
    player, _ = _player([FLAC_48K])
    cast("MagicMock", player.api).roles_by_family.return_value = []

    with patch.object(SendspinBasePlayer, "get_config_entries", AsyncMock(return_value=[])):
        keys = {entry.key for entry in await player.get_config_entries()}

    assert player.playback_quality_codecs == {}
    assert CONF_PLAYBACK_QUALITY not in keys


@pytest.mark.parametrize(
    ("playback_quality", "session_rate", "plays"),
    [
        # by default the client's own codec, at the session rate
        (None, 44100, (AudioCodec.FLAC, 44100, 16)),
        ("lossless_compressed", 96000, (AudioCodec.FLAC, 96000, 24)),
        ("lossless_uncompressed", 44100, (AudioCodec.PCM, 44100, 24)),
        # a rate the codec does not have, or no session: its first format
        ("lossless_uncompressed", 96000, (AudioCodec.PCM, 48000, 16)),
        ("lossless_uncompressed", None, (AudioCodec.PCM, 48000, 16)),
        # Opus has no 44.1 kHz
        ("compressed", 44100, (AudioCodec.OPUS, 48000, 16)),
        ("compressed", 48000, (AudioCodec.OPUS, 48000, 16)),
    ],
)
async def test_level_plays_its_codec_at_the_session_rate(
    playback_quality: str | None,
    session_rate: int | None,
    plays: tuple[AudioCodec, int, int],
) -> None:
    """The client plays the codec of the level, in the format of that codec for the session."""
    codec, sample_rate, bit_depth = plays
    player, role = _player(ALL_CODECS, playback_quality=playback_quality)
    player._session_sample_rate = session_rate

    await player._apply_preferred_format()

    assert role.preferred_codec == codec
    assert role.preferred_format == SendspinAudioFormat(sample_rate, bit_depth, 2)
    if session_rate is not None:
        # the format a session start predicts is the one it sets
        assert player._played_session_format(role, session_rate) == (
            SendspinAudioFormat(sample_rate, bit_depth, 2),
            codec,
        )


async def test_default_level_at_the_rate_of_its_first_format_sets_no_format() -> None:
    """The client's own first format is left to the client, as it plays without a setting."""
    player, role = _player(ALL_CODECS)
    player._session_sample_rate = 48000

    await player._apply_preferred_format()

    assert role._state().preferred_format_override is None
    assert role.preferred_format == SendspinAudioFormat(48000, 16, 2)


def _asks_for(role: PlayerV1Role, fmt: SupportedAudioFormat) -> None:
    """Let a client ask for a format of its own in its state, as it does on connect."""
    role.on_initial_client_state(ClientStatePayload(player=PlayerStatePayload(format=fmt)))


async def test_default_level_is_the_codec_the_client_asks_for() -> None:
    """A client that asks for another codec than it lists first has that level as its default."""
    player, role = _player([FLAC_48K, FLAC_44K, OPUS_48K])
    _asks_for(role, OPUS_48K)
    player._session_sample_rate = 48000

    assert player.default_playback_quality is PlaybackQuality.COMPRESSED
    await player._apply_preferred_format()

    # nothing is picked, so the client keeps the format it asks for
    assert role._state().preferred_format_override is None
    assert role.preferred_codec == AudioCodec.OPUS


async def test_a_default_worked_out_before_the_client_asked_does_not_count_as_picked() -> None:
    """The entry default of a client that attached before it asked for a format is no pick."""
    player, role = _player([FLAC_48K, FLAC_44K, OPUS_48K])
    # the config was built from the first format, before the client state came in
    cast("MagicMock", player._config).get_value.side_effect = lambda key, default=None: (
        "lossless_compressed" if key == CONF_PLAYBACK_QUALITY else default
    )
    _asks_for(role, OPUS_48K)
    player._session_sample_rate = 48000

    await player._apply_preferred_format()

    assert role._state().preferred_format_override is None
    assert role.preferred_codec == AudioCodec.OPUS


async def test_a_picked_level_wins_over_the_codec_the_client_asks_for() -> None:
    """A level other than the client's own plays, also at the rate of its first format."""
    player, role = _player([FLAC_48K, FLAC_44K, OPUS_48K], playback_quality="lossless_compressed")
    _asks_for(role, OPUS_48K)
    player._session_sample_rate = 48000

    await player._apply_preferred_format()

    assert role.preferred_codec == AudioCodec.FLAC
    assert role.preferred_format == SendspinAudioFormat(48000, 16, 2)


async def test_level_the_client_does_not_offer_plays_its_own_codec() -> None:
    """A stored level whose codec the client does not offer (anymore) plays its own codec."""
    player, role = _player([FLAC_48K, FLAC_44K], playback_quality="compressed")
    player._session_sample_rate = 44100

    await player._apply_preferred_format()

    assert role.preferred_codec == AudioCodec.FLAC
    assert role.preferred_format == SendspinAudioFormat(44100, 16, 2)
    assert player.output_codec == ContentType.FLAC
