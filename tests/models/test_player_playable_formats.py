"""Tests for ``PlayerProtocol.playable_formats`` and the pairs a player plays a codec in."""

from __future__ import annotations

from unittest.mock import MagicMock

from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER
from music_assistant_models.enums import ContentType

from music_assistant.constants import CONF_SAMPLE_RATES
from music_assistant.models.player_protocol import PlayableFormat, PlayerProtocol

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


def test_formats_of_a_player_that_declares_nothing() -> None:
    """Without rates of its own or a selection, every codec plays in the safe fallback."""
    player = _player()

    assert player.playable_formats == [
        PlayableFormat(ContentType.WAV, (44100,), (16,)),
        PlayableFormat(ContentType.FLAC, (44100,), (16,)),
        PlayableFormat(ContentType.MP3, (44100,), (16,)),
    ]


def test_formats_follow_the_declared_sample_rates() -> None:
    """Every codec plays in the pairs a player declares, grouped by their bit depths."""
    declared = [(44100, 16), (48000, 16), (96000, 16), (96000, 24)]
    player = _player(attr_supported=declared)

    assert player.playable_formats == [
        PlayableFormat(codec, sample_rates, bit_depths)
        for codec in (ContentType.WAV, ContentType.FLAC, ContentType.MP3)
        for sample_rates, bit_depths in (((44100, 48000), (16,)), ((96000,), (16, 24)))
    ]
    for codec in (None, ContentType.WAV, ContentType.FLAC, ContentType.MP3):
        assert player.get_supported_sample_rates(codec) == declared


def test_formats_follow_the_selection_of_the_user() -> None:
    """Every codec plays in the pairs the user selected."""
    selection = [(44100, 16), (48000, 24)]
    player = _player(config_value=_stored(selection))

    assert player.playable_formats == [
        PlayableFormat(codec, sample_rates, bit_depths)
        for codec in (ContentType.WAV, ContentType.FLAC, ContentType.MP3)
        for sample_rates, bit_depths in (((44100,), (16,)), ((48000,), (24,)))
    ]
    for codec in (None, ContentType.WAV, ContentType.FLAC, ContentType.MP3):
        assert player.get_supported_sample_rates(codec) == selection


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
    attr_supported: list[tuple[int, int]] | None = None,
    config_value: list[str] | None = None,
) -> PlayerProtocol:
    """Construct a protocol instance without invoking the real __init__."""
    player = object.__new__(cls)
    player._cache = {}
    player._attr_supported_sample_rates = attr_supported
    config = MagicMock()
    config.get_value = MagicMock(
        side_effect=lambda key, default=None: config_value if key == CONF_SAMPLE_RATES else default
    )
    player._config = config
    return player
