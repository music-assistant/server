"""Tests for bass management in the output plan of a player that plays 5.1 or 7.1."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.dsp import (
    AudioChannel,
    DSPConfig,
    DSPFilter,
    HighLowPassFilter,
    HighLowPassMode,
    HighLowPassSlope,
    ParametricEQFilter,
    SafetyLimiterFilter,
)

from music_assistant.constants import CONF_BASS_MANAGEMENT, CONF_CROSSOVER_FREQUENCY
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.dsp import (
    STREAM_SPEAKERS,
    bass_to_lfe_filter,
    filter_to_ffmpeg_params,
    lfe_limiter_filter,
)
from tests.controllers.streams.multi_channel_rig import RATE
from tests.controllers.streams.test_stream_channel_count import WIDE
from tests.controllers.streams.test_stream_channel_count import _Rig as _ChannelCountRig
from tests.helpers.test_dsp_bass_management import (
    BASS_GAIN,
    low_passed,
    speaker_tones,
    tone_level,
    tone_phasor,
)
from tests.helpers.test_dsp_multi_channel import _band, _format, _render

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.controllers.streams.audio_processing import AudioOutputPlan

# the filters of a player whose DSP is on: a band on one speaker and the limiter of the user
BAND = (
    "biquad=b0=1.0327090305973345:b1=-1.9828897227476208:b2=0.9672909694026653"
    ":a0=1.1302169962265265:a1=-1.9828897227476208:a2=0.8697830037734735:c=FC"
)
USER_LIMITER = "alimiter=limit=-2.0dB:level=false:asc=true:latency=true"
USER_FILTERS: list[DSPFilter] = [_band(AudioChannel.FC, 1000.0), SafetyLimiterFilter(enabled=True)]
# the main speakers of each layout, as the high-pass names them
MAIN_SPEAKERS = {6: "FL+FR+FC+BL+BR", 8: "FL+FR+FC+BL+BR+SL+SR"}


def _plan(
    channels: int,
    stored: dict[str, ConfigValueType],
    filters: list[DSPFilter] | None = None,
) -> AudioOutputPlan:
    """
    Return the output plan of a player.

    :param channels: The channel count of its stream.
    :param stored: The settings stored for its protocol, by key.
    :param filters: The filters of its DSP, None while its DSP is off.
    """
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=filters is not None, filters=filters or []
    )
    mass.config.get_protocol_value.side_effect = lambda _id, key, default=None: stored.get(
        key, default
    )
    mass.config.get_dsp_irs.return_value = []
    mass.storage_path = "/storage"
    mass.room_correction.playing_profile.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    return audio.get_player_output_plan("player-1", _format(channels), _format(channels))


def _high_pass(channels: int, frequency: int) -> str:
    """Return one section of the high-pass of the main speakers."""
    high_pass = HighLowPassFilter(
        enabled=True,
        mode=HighLowPassMode.HIGH_PASS,
        frequency=frequency,
        slope=HighLowPassSlope.DB12,
    )
    (section,) = filter_to_ffmpeg_params(high_pass, _format(channels), ir_dir="", irs={})
    assert isinstance(section, str)
    return section


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize("frequency", [None, 120])
def test_the_bass_and_its_limiter_play_ahead_of_the_dsp(
    channels: int, frequency: int | None
) -> None:
    """The plan moves the bass, holds the LFE, high-passes the speakers, then runs the DSP."""
    stored: dict[str, ConfigValueType] = {CONF_BASS_MANAGEMENT: True}
    if frequency is not None:
        stored[CONF_CROSSOVER_FREQUENCY] = frequency
    high_pass = _high_pass(channels, frequency or 80)

    plan = _plan(channels, stored, USER_FILTERS)

    assert plan.filter_params == [
        bass_to_lfe_filter(_format(channels), frequency or 80),
        lfe_limiter_filter(_format(channels)),
        high_pass,
        high_pass,
        BAND,
        USER_LIMITER,
    ]
    assert high_pass.endswith(f":c={MAIN_SPEAKERS[channels]}")
    assert plan.alters_audio


@pytest.mark.parametrize("channels", [6, 8])
def test_a_player_without_bass_management_keeps_its_plan(channels: int) -> None:
    """With the setting off the plan holds the filters of the user and nothing else."""
    assert _plan(channels, {}, USER_FILTERS).filter_params == [BAND, USER_LIMITER]
    plan = _plan(channels, {CONF_BASS_MANAGEMENT: False, CONF_CROSSOVER_FREQUENCY: 120})
    assert plan.filter_params == []
    assert not plan.alters_audio


def test_a_stereo_stream_plays_no_bass_management() -> None:
    """A setting that stays stored while the player gets stereo changes nothing of its plan."""
    stored: dict[str, ConfigValueType] = {CONF_BASS_MANAGEMENT: True}

    assert _plan(2, stored, USER_FILTERS).filter_params == [USER_LIMITER]
    plan = _plan(2, stored)
    assert plan.filter_params == []
    assert not plan.alters_audio


@pytest.mark.parametrize("channels", [6, 8])
def test_bass_management_counts_as_processing_without_a_filter_of_the_user(channels: int) -> None:
    """A player whose DSP is off is still not played as its source is, and lists no filter."""
    plan = _plan(channels, {CONF_BASS_MANAGEMENT: True})

    assert plan.alters_audio
    assert plan.output_details.dsp is not None
    assert plan.output_details.dsp.filters == []
    assert len(plan.filter_params) == 4


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize("frequency", [40, 80, 160])
def test_the_subwoofer_and_the_speaker_add_up_to_the_source(channels: int, frequency: int) -> None:
    """What the high-pass takes off a main speaker is what the LFE gets of it, 10 dB lower."""
    source = speaker_tones(channels, {"SL": (frequency, 0.5)})
    plan = _plan(channels, {CONF_BASS_MANAGEMENT: True})

    output = _render(plan.filter_params, channels, source.tobytes())

    on_the_lfe = tone_phasor(output, "LFE", frequency)
    assert abs(on_the_lfe) == pytest.approx(0.5 * BASS_GAIN * low_passed(frequency, 80), rel=0.003)
    on_the_speaker = tone_phasor(output, "SL", frequency)
    # added with their phase, as the speaker and the subwoofer add up in the room
    assert abs(on_the_speaker + on_the_lfe / BASS_GAIN) == pytest.approx(0.5, rel=0.003)
    assert output.shape == source.shape


@pytest.mark.parametrize("channels", [6, 8])
def test_the_main_speakers_play_as_their_high_pass_alone_gives_them(channels: int) -> None:
    """Moving the bass and holding the LFE change no sample of a main speaker."""
    speakers = STREAM_SPEAKERS[channels]
    source = speaker_tones(
        channels, {speaker: (40 + 20 * index, 0.25) for index, speaker in enumerate(speakers)}
    )
    plan = _plan(channels, {CONF_BASS_MANAGEMENT: True})

    output = _render(plan.filter_params, channels, source.tobytes())

    high_passed = _render([_high_pass(channels, 80)] * 2, channels, source.tobytes())
    for index, speaker in enumerate(speakers):
        if speaker != "LFE":
            assert np.array_equal(output[:, index], high_passed[:, index]), speaker


def test_a_filter_on_the_lfe_works_on_the_bass_it_got() -> None:
    """The DSP of the player runs on what each speaker plays, the moved bass included."""
    source = speaker_tones(6, {"FL": (40, 0.5)})
    cut: list[DSPFilter] = [_band(AudioChannel.LFE, 40.0, gain=-12.0)]
    plan = _plan(6, {CONF_BASS_MANAGEMENT: True}, cut)

    output = _render(plan.filter_params, 6, source.tobytes())

    assert tone_level(output, "LFE", 40) == pytest.approx(
        0.5 * BASS_GAIN * low_passed(40, 80) * 10 ** (-12 / 20), rel=0.003
    )


@pytest.mark.parametrize("channels", [6, 8])
def test_the_dsp_of_the_player_gets_an_lfe_within_full_scale(channels: int) -> None:
    """Loud bass on every main speaker reaches the DSP of the player on an LFE within full scale."""
    main_speakers = [speaker for speaker in STREAM_SPEAKERS[channels] if speaker != "LFE"]
    source = speaker_tones(channels, dict.fromkeys(main_speakers, (40, 1.0)))
    plan = _plan(channels, {CONF_BASS_MANAGEMENT: True}, USER_FILTERS)

    output = _render(
        plan.filter_params[: plan.filter_params.index(BAND)], channels, source.tobytes()
    )

    assert np.abs(output[:, STREAM_SPEAKERS[channels].index("LFE")]).max() <= 1.0


@pytest.mark.parametrize("channels", [6, 8])
def test_the_safety_limiter_turns_the_speakers_down_as_for_a_full_scale_channel(
    channels: int,
) -> None:
    """Loud bass on every main speaker asks no more of the Safety Limiter than a full-scale LFE."""
    main_speakers = [speaker for speaker in STREAM_SPEAKERS[channels] if speaker != "LFE"]
    limiter: list[DSPFilter] = [SafetyLimiterFilter(enabled=True)]
    tone = (0.1 * np.sin(2 * np.pi * 1000 * np.arange(2 * RATE) / RATE)).astype("<f4")
    loud_bass = speaker_tones(channels, dict.fromkeys(main_speakers, (40, 0.9)))
    loud_bass[:, 0] += tone
    full_scale = speaker_tones(channels, {"LFE": (40, 1.0)})
    full_scale[:, 0] += tone

    def _turned_down(source: np.ndarray[Any, Any], stored: dict[str, ConfigValueType]) -> float:
        output = _render(_plan(channels, stored, limiter).filter_params, channels, source.tobytes())
        return float(20 * np.log10(0.1 / tone_level(output, "FL", 1000)))

    for_full_scale = _turned_down(full_scale, {})
    assert 1.5 < for_full_scale < 2.5
    assert _turned_down(loud_bass, {CONF_BASS_MANAGEMENT: True}) < for_full_scale + 0.25


def test_a_gain_of_the_user_works_on_the_lfe_as_on_every_speaker() -> None:
    """A gain of the user behind bass management raises the LFE as it raises the front left."""
    source = speaker_tones(6, {"FL": (300, 0.5), "LFE": (40, 0.5)})
    gain: list[DSPFilter] = [ParametricEQFilter(enabled=True, preamp=12.0, bands=[])]
    plan = _plan(6, {CONF_BASS_MANAGEMENT: True}, gain)

    output = _render(plan.filter_params, 6, source.tobytes())

    assert tone_level(output, "LFE", 40) == pytest.approx(0.5 * 10 ** (12 / 20), rel=0.003)
    # the front left plays what its high-pass leaves
    assert tone_level(output, "FL", 300) == pytest.approx(
        0.5 * 10 ** (12 / 20) * (1 - low_passed(300, 80)), rel=0.003
    )


class _Rig(_ChannelCountRig):
    """The audio side of the streams controller, with settings stored per protocol."""

    def __init__(self) -> None:
        """Set up without players and with nothing stored."""
        super().__init__()
        self.values: dict[tuple[str, str], ConfigValueType] = {}
        self.mass.config.get_protocol_value = MagicMock(
            side_effect=lambda protocol_id, key, default=None: self.values.get(
                (protocol_id, key), default
            )
        )


def test_a_protocol_that_rides_on_another_one_plays_its_bass_management() -> None:
    """The setting and its frequency are read where the output channels of the stream are."""
    rig = _Rig()
    rig.protocol("underlying", WIDE)
    rig.values["underlying", CONF_BASS_MANAGEMENT] = True
    rig.values["underlying", CONF_CROSSOVER_FREQUENCY] = 120
    riding = rig.protocol("riding", WIDE, domain="other")

    assert rig.audio._get_bass_management_params(riding, "riding", _format(6)) == []
    riding._attr_underlying_protocol_id = "underlying"
    params = rig.audio._get_bass_management_params(riding, "riding", _format(6))
    assert params[0] == bass_to_lfe_filter(_format(6), 120)
