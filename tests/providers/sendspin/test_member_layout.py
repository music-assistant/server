"""Tests for the 5.1 and 7.1 layouts of a Sendspin player: its formats and what it is streamed in."""

from __future__ import annotations

import pytest
from aiosendspin.models import AudioCodec
from aiosendspin.models.player import SupportedAudioFormat
from music_assistant_models.enums import ContentType

from music_assistant.models.player_protocol import PlayableFormat, playable_formats_for
from tests.providers.sendspin.test_playback_quality import ALL_CODECS
from tests.providers.sendspin.test_session_sample_rate import (
    FLAC_44K,
    FLAC_48K,
    FLAC_96K,
    OPUS_48K,
    _player,
)


def _flac(channels: int, sample_rate: int = 48000, bit_depth: int = 24) -> SupportedAudioFormat:
    """Return a FLAC format of a client in a number of channels."""
    return SupportedAudioFormat(
        codec=AudioCodec.FLAC, channels=channels, sample_rate=sample_rate, bit_depth=bit_depth
    )


PCM_8CH = SupportedAudioFormat(codec=AudioCodec.PCM, channels=8, sample_rate=48000, bit_depth=16)


@pytest.mark.parametrize(
    "formats", [[FLAC_48K], [OPUS_48K, FLAC_48K, FLAC_44K], ALL_CODECS, [FLAC_96K, FLAC_44K]]
)
def test_a_client_without_a_layout_keeps_its_playable_formats(
    formats: list[SupportedAudioFormat],
) -> None:
    """A client that lists stereo formats only has the playable formats it had without layouts."""
    player, role = _player(formats)

    assert player.playable_formats == playable_formats_for(
        [ContentType(fmt.codec.value) for fmt in formats], player._played_sample_rates(role)
    )
    assert all(playable.channels == (2,) for playable in player.playable_formats)


def test_a_layout_is_listed_with_the_rates_of_its_own_formats() -> None:
    """Each layout a client lists is a playable format of its codec, with its own rates."""
    player, _ = _player(
        [FLAC_48K, FLAC_96K, _flac(6), _flac(6, 96000), _flac(6, 48000, 16), _flac(8), PCM_8CH]
    )

    layouts = [playable for playable in player.playable_formats if playable.channels != (2,)]

    assert layouts == [
        PlayableFormat(ContentType.FLAC, (48000,), (16, 24), channels=(6,)),
        PlayableFormat(ContentType.FLAC, (96000,), (24,), channels=(6,)),
        PlayableFormat(ContentType.FLAC, (48000,), (24,), channels=(8,)),
        PlayableFormat(ContentType.PCM, (48000,), (16,), channels=(8,)),
    ]
