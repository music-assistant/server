"""Tests for ``PlayerProtocol.playable_formats`` and the pairs a player plays a codec in."""

from __future__ import annotations

from unittest.mock import MagicMock

from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER
from music_assistant_models.enums import ContentType

from music_assistant.constants import CONF_SAMPLE_RATES, PlaybackQuality
from music_assistant.models.player_protocol import (
    PlayableFormat,
    PlayerProtocol,
    playable_formats_for,
)

ALL_FOUR = [(44100, 16), (44100, 24), (48000, 16), (48000, 24)]


class _WavAt16BitPlayer(PlayerProtocol):
    """A player that plays WAV in 16 bit only, and FLAC in 16 and 24 bit."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs the player plays, with the sample rates and bit depths of each."""
        return [
            PlayableFormat(ContentType.WAV, (44100, 48000), (16,)),
            PlayableFormat(ContentType.FLAC, (44100, 48000), (16, 24)),
        ]


class _DeclaringPlayer(PlayerProtocol):
    """A player that plays WAV, FLAC and MP3 in the pairs of its formats, without a setting."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs the player plays, with the sample rates and bit depths of each."""
        return playable_formats_for(
            (ContentType.WAV, ContentType.FLAC, ContentType.MP3),
            [(44100, 16), (48000, 16), (96000, 16), (96000, 24)],
        )

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the formats are what the player plays."""
        return True


class _LevelsPlayer(PlayerProtocol):
    """A player with two codecs of one level and a format in an unknown codec."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs the player plays, with the sample rates and bit depths of each."""
        return [
            PlayableFormat(ContentType.FLAC, (44100,), (16,)),
            PlayableFormat(ContentType.UNKNOWN, (48000,), (16,)),
            PlayableFormat(ContentType.MP3, (44100,), (16,)),
            PlayableFormat(ContentType.ALAC, (44100,), (16,)),
        ]


def test_formats_of_a_player_that_declares_nothing() -> None:
    """Without a selection, every codec of the default formats plays in the safe fallback."""
    player = _player()

    assert [playable.codec for playable in player.playable_formats] == [
        ContentType.WAV,
        ContentType.FLAC,
        ContentType.MP3,
    ]
    for codec in (None, ContentType.WAV, ContentType.FLAC, ContentType.MP3):
        assert player.get_supported_sample_rates(codec) == [(44100, 16)]


def test_formats_are_grouped_by_their_bit_depths() -> None:
    """Pairs given for codecs become a format per set of bit depths that rates share."""
    player = _player(_DeclaringPlayer)

    assert player.playable_formats == [
        PlayableFormat(codec, sample_rates, bit_depths)
        for codec in (ContentType.WAV, ContentType.FLAC, ContentType.MP3)
        for sample_rates, bit_depths in (((44100, 48000), (16,)), ((96000,), (16, 24)))
    ]
    for codec in (None, ContentType.WAV, ContentType.FLAC, ContentType.MP3):
        assert player.get_supported_sample_rates(codec) == [
            (44100, 16),
            (48000, 16),
            (96000, 16),
            (96000, 24),
        ]


def test_formats_follow_the_selection_of_the_user() -> None:
    """Every codec plays in the pairs the user selected."""
    selection = [(44100, 16), (48000, 24)]
    player = _player(config_value=_stored(selection))

    for codec in (None, ContentType.WAV, ContentType.FLAC, ContentType.MP3):
        assert player.get_supported_sample_rates(codec) == selection


def test_levels_follow_the_codecs_of_the_formats() -> None:
    """The first codec of a level gives the level its codec; an unknown codec gives none."""
    player = _player(_LevelsPlayer)

    assert player.playback_quality_codecs == {
        PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
        PlaybackQuality.COMPRESSED: ContentType.MP3,
    }


def test_default_formats_have_the_three_levels() -> None:
    """A player that declares nothing offers WAV, FLAC and MP3."""
    assert _player().playback_quality_codecs == {
        PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
        PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
        PlaybackQuality.COMPRESSED: ContentType.MP3,
    }


def test_codec_without_a_format_gets_every_pair() -> None:
    """A codec the player lists no format for is not limited."""
    player = _player(_WavAt16BitPlayer, config_value=_stored(ALL_FOUR))

    assert player.get_supported_sample_rates(ContentType.AAC) == ALL_FOUR


def test_codec_is_limited_to_the_bit_depths_it_plays_in() -> None:
    """A pair with more bits than a codec takes plays in the most bits it does take."""
    player = _player(_WavAt16BitPlayer, config_value=_stored(ALL_FOUR))

    assert player.get_supported_sample_rates(ContentType.WAV) == [(44100, 16), (48000, 16)]
    assert player.get_supported_sample_rates(ContentType.FLAC) == ALL_FOUR
    assert player.get_supported_sample_rates() == ALL_FOUR


def test_selection_of_the_user_narrows_the_formats_of_a_codec() -> None:
    """The sample rates the user leaves out are left out for every codec."""
    player = _player(_WavAt16BitPlayer, config_value=_stored([(48000, 24)]))

    assert player.get_supported_sample_rates(ContentType.WAV) == [(48000, 16)]
    assert player.get_supported_sample_rates(ContentType.FLAC) == [(48000, 24)]


def test_selection_outside_the_formats_of_a_codec_gives_all_its_formats() -> None:
    """A codec that plays in none of the selected sample rates keeps its own formats."""
    player = _player(_WavAt16BitPlayer, config_value=_stored([(96000, 24)]))

    assert player.get_supported_sample_rates(ContentType.WAV) == [(44100, 16), (48000, 16)]


def _stored(pairs: list[tuple[int, int]]) -> list[str]:
    """Return sample rate and bit depth pairs as the sample rates setting stores them."""
    return [f"{sample_rate}{MULTI_VALUE_SPLITTER}{bit_depth}" for sample_rate, bit_depth in pairs]


def _player(
    cls: type[PlayerProtocol] = PlayerProtocol,
    *,
    config_value: list[str] | None = None,
) -> PlayerProtocol:
    """Construct a protocol instance without invoking the real __init__."""
    player = object.__new__(cls)
    player._cache = {}
    config = MagicMock()
    config.get_value = MagicMock(
        side_effect=lambda key, default=None: config_value if key == CONF_SAMPLE_RATES else default
    )
    player._config = config
    return player
