"""Tests for the sample rates a Sonos player offers and resolves to."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER
from music_assistant_models.enums import ContentType

from music_assistant.constants import CONF_SAMPLE_RATES, PlaybackQuality
from music_assistant.models.player import DeviceInfo
from music_assistant.models.player_protocol import Delivery, PlayableFormat
from music_assistant.providers.sonos.player import SonosPlayer
from tests.common import mock_player_mass

HI_RES_MODEL = "Era 300"
# a model from NON_HIRES_MODELS, which is kept at 16 bit
NON_HI_RES_MODEL = "Connect:Amp"


def _make_player(model: str, config_value: Any = None, model_id: str | None = None) -> SonosPlayer:
    """
    Create a SonosPlayer for the given model.

    :param model: The model name.
    :param config_value: The stored rate selection, if there is one.
    :param model_id: The model number, if the speaker names one.
    """
    player = SonosPlayer.__new__(SonosPlayer)
    player.mass = mock_player_mass()
    player._protocol_id = "sonos_player"
    player._attr_device_info = DeviceInfo(model=model, manufacturer="Sonos", model_id=model_id)
    player._cache = {}
    config = MagicMock()
    config.get_value = lambda key, default=None: (
        config_value if key == CONF_SAMPLE_RATES else default
    )
    player._config = config
    return player


async def _sample_rates_entry(player: SonosPlayer) -> Any:
    """Return the sample rates config entry the player offers."""
    entries = await player.get_config_entries()
    return next(entry for entry in entries if entry.key == CONF_SAMPLE_RATES)


async def test_player_offers_the_sample_rates_setting() -> None:
    """The setting has to come from the player, otherwise it never reaches the user."""
    entry = await _sample_rates_entry(_make_player(HI_RES_MODEL))

    assert entry.options
    assert [option.value for option in entry.options] == [
        f"44100{MULTI_VALUE_SPLITTER}16",
        f"44100{MULTI_VALUE_SPLITTER}24",
        f"48000{MULTI_VALUE_SPLITTER}16",
        f"48000{MULTI_VALUE_SPLITTER}24",
    ]


async def test_non_hi_res_model_is_not_offered_24_bit() -> None:
    """Sonos plays the older models back at 16 bit, so 24 bit is not a real choice there."""
    entry = await _sample_rates_entry(_make_player(NON_HI_RES_MODEL))

    assert [option.value for option in entry.options or []] == [
        f"44100{MULTI_VALUE_SPLITTER}16",
        f"48000{MULTI_VALUE_SPLITTER}16",
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (HI_RES_MODEL, [(44100, 16), (44100, 24), (48000, 16), (48000, 24)]),
        (NON_HI_RES_MODEL, [(44100, 16), (48000, 16)]),
    ],
)
async def test_default_selection_covers_the_hardware_range(
    model: str, expected: list[tuple[int, int]]
) -> None:
    """Out of the box the player keeps every rate its hardware accepts."""
    entry = await _sample_rates_entry(_make_player(model))
    # a player whose setting is left alone reports the entry's default back
    player = _make_player(model, config_value=entry.default_value)

    assert player.get_supported_sample_rates() == expected


async def test_selection_narrows_the_output_format() -> None:
    """Selecting a single pair is what pins the output to one format."""
    player = _make_player(HI_RES_MODEL, config_value=[f"48000{MULTI_VALUE_SPLITTER}16"])

    assert player.get_supported_sample_rates() == [(48000, 16)]


async def test_wav_plays_in_16_bit_only() -> None:
    """A speaker passes on 16 bits of a WAV, so 24 bit is left to FLAC."""
    entry = await _sample_rates_entry(_make_player(HI_RES_MODEL))
    player = _make_player(HI_RES_MODEL, config_value=entry.default_value)

    assert player.playable_formats == [
        PlayableFormat(ContentType.WAV, (44100, 48000), (16,)),
        PlayableFormat(ContentType.FLAC, (44100, 48000), (16, 24), (Delivery.HLS,)),
        PlayableFormat(ContentType.MP3, (44100, 48000), (16,)),
    ]
    assert player.get_supported_sample_rates(ContentType.WAV) == [(44100, 16), (48000, 16)]
    assert player.get_supported_sample_rates(ContentType.FLAC) == [
        (44100, 16),
        (44100, 24),
        (48000, 16),
        (48000, 24),
    ]


def test_flac_goes_out_as_hls_and_wav_and_mp3_as_a_file() -> None:
    """A speaker gets FLAC only as an HLS stream, a track in WAV or MP3 as a file."""
    player = _make_player(HI_RES_MODEL)

    assert player.deliveries_for(ContentType.FLAC) == (Delivery.HLS,)
    assert player.deliveries_for(ContentType.WAV) == (Delivery.FILE, Delivery.STREAM)
    assert player.deliveries_for(ContentType.MP3) == (Delivery.FILE, Delivery.STREAM)


async def test_non_hi_res_model_plays_every_codec_in_16_bit() -> None:
    """The older models are kept at 16 bit in every codec."""
    player = _make_player(NON_HI_RES_MODEL)

    assert all(playable.bit_depths == (16,) for playable in player.playable_formats)


@pytest.mark.parametrize(
    ("model", "model_id"),
    [("Beam", "S31"), ("Arc", None), ("Arc SL", None), ("Arc Ultra", None), ("Beam Ultra", None)],
    ids=["beam gen 2", "arc", "arc sl", "arc ultra", "beam ultra"],
)
def test_a_soundbar_with_dolby_digital_plus_plays_5_1_in_that_codec_only(
    model: str, model_id: str | None
) -> None:
    """Such a soundbar lists six channels in that codec alone, and decodes its Atmos itself."""
    player = _make_player(model, model_id=model_id)

    six_channel_formats = [x for x in player.playable_formats if 6 in x.channels]
    assert six_channel_formats == [
        PlayableFormat(
            ContentType.EAC3,
            (48000,),
            (16, 24),
            (Delivery.HLS,),
            channels=(2, 6),
            passthrough=True,
        )
    ]
    assert [x for x in player.playable_formats if x not in six_channel_formats] == _make_player(
        "Beam"
    ).playable_formats


@pytest.mark.parametrize(
    ("model", "model_id"),
    [
        ("Beam", "S14"),
        ("Beam", None),
        ("Ray", None),
        (HI_RES_MODEL, "S41"),
        (NON_HI_RES_MODEL, None),
    ],
    ids=["beam gen 1", "beam without a model number", "ray", "era 300", "connect:amp"],
)
def test_a_speaker_that_is_not_listed_for_5_1_stays_stereo(
    model: str, model_id: str | None
) -> None:
    """A speaker that is not known to play 5.1 lists no codec with more than two channels."""
    player = _make_player(model, model_id=model_id)

    assert {x.channels for x in player.playable_formats} == {(2,)}
    assert not any(x.passthrough for x in player.playable_formats)


def test_dolby_digital_plus_is_no_playback_quality() -> None:
    """The levels of a soundbar for music in stereo are those of any speaker."""
    player = _make_player("Beam", model_id="S31")

    assert player.playback_quality_codecs == {
        PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
        PlaybackQuality.LOSSLESS_COMPRESSED: ContentType.FLAC,
        PlaybackQuality.COMPRESSED: ContentType.MP3,
    }


@pytest.mark.parametrize("selected", [None, [f"44100{MULTI_VALUE_SPLITTER}16"]])
def test_dolby_digital_plus_goes_out_at_48_khz(selected: list[str] | None) -> None:
    """Whatever sample rates the user selected, as the codec has no other one."""
    player = _make_player("Beam", config_value=selected, model_id="S31")

    rates = player.get_supported_sample_rates(ContentType.EAC3, 6)
    assert {sample_rate for sample_rate, _ in rates} == {48000}


async def test_player_no_longer_declares_its_rates() -> None:
    """Declaring them would make the config controller skip the setting entirely."""
    player = _make_player(HI_RES_MODEL)

    assert player.declares_supported_sample_rates is False
