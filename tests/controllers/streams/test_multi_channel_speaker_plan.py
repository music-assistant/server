"""
The output plan of a speaker of a multi-channel player.

A stereo pair and a player with a subwoofer alone play in a stereo stream: their plans are
checked to the character. A player with a centre, surround or rear speakers plays in a 5.1 or
7.1 stream, of which each speaker picks its channels: those plans are checked to the
character too, and on the audio they make.
"""

from __future__ import annotations

import subprocess
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.dsp import (
    AudioChannel,
    DSPConfig,
    DSPFilter,
    GainFilter,
    SafetyLimiterFilter,
    SpeakerDistanceFilter,
)
from music_assistant_models.enums import ChannelLayout, SpeakerChannel

from music_assistant.constants import (
    CONF_BASS_MANAGEMENT,
    CONF_CROSSOVER_FREQUENCY,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_SUBWOOFER_LEVEL,
    CONF_SUBWOOFER_OWN_CROSSOVER,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.dsp import ComplexFilter
from music_assistant.helpers.ffmpeg import get_ffmpeg_args, get_layout_stream_channels
from tests.controllers.streams.multi_channel_rig import RATE
from tests.helpers.test_dsp_bass_management import (
    LOW_PASS_80,
    low_passed,
    speaker_tones,
    tone_phasor,
)
from tests.helpers.test_dsp_multi_channel import _band
from tests.helpers.test_layout_filter import _into_layout
from tests.helpers.test_stereo_source_filter import _level, _pcm_format, _power, _to_frames

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.controllers.streams.audio_processing import AudioOutputPlan

C = SpeakerChannel
DSP_GAIN = "volume=-2.0dB"
MONO_SUM = "pan=stereo|c0=0.5*FL+0.5*FR|c1=0.5*FL+0.5*FR"
HIGH_PASS_80 = (
    "biquad=b0=0.9999725846827561:b1=-1.9999451693655121:b2=0.9999725846827561"
    ":a0=1.007404669559719:a1=-1.9998903387310243:a2=0.992595330440281"
)
LOW_PASS_120 = (
    "biquad=b0=6.168375916970614e-05:b1=0.00012336751833941229:b2=6.168375916970614e-05"
    ":a0=1.0111067505854372:a1=-1.9997532649633212:a2=0.9888932494145628"
)
HIGH_PASS_120 = (
    "biquad=b0=0.9999383162408303:b1=-1.9998766324816606:b2=0.9999383162408303"
    ":a0=1.0111067505854372:a1=-1.9997532649633212:a2=0.9888932494145628"
)
LOW_PASS_120_AT_44100 = (
    "biquad=b0=7.307595159300462e-05:b1=0.00014615190318600924:b2=7.307595159300462e-05"
    ":a0=1.0120888884102957:a1=-1.999707696193628:a2=0.9879111115897042"
)
LOW_PASS_200 = (
    "biquad=b0=0.00017133751222137006:b1=0.0003426750244427401:b2=0.00017133751222137006"
    ":a0=1.0185098976592668:a1=-1.9993146499511145:a2=0.9814901023407332"
)
LIMITER = "alimiter=limit=0dB:level=false:asc=true:latency=true"
# the settings of a player with a subwoofer, as stored for its protocol
CROSSOVER_120: dict[str, ConfigValueType] = {
    CONF_CROSSOVER_FREQUENCY: 120,
    CONF_SUBWOOFER_LEVEL: -3,
}
FULL_RANGE: dict[str, ConfigValueType] = {CONF_HIGH_PASS_MAIN_SPEAKERS: False}
OWN_CROSSOVER: dict[str, ConfigValueType] = {CONF_SUBWOOFER_OWN_CROSSOVER: True}
OWN_CROSSOVER_QUIETER: dict[str, ConfigValueType] = {**OWN_CROSSOVER, CONF_SUBWOOFER_LEVEL: -4}
# what the subwoofer plays of the bass of each main speaker and of the LFE of the audio
BASS_GAIN, LFE_GAIN = 0.5, 1.58


def _server(
    values: dict[str, ConfigValueType] | None = None, filters: list[DSPFilter] | None = None
) -> MagicMock:
    """
    Return a server that holds the settings and the DSP of a multi-channel player.

    :param values: The settings stored for the protocol of the player, by key.
    :param filters: The filters of the DSP of the player, None while its DSP is off.
    """
    stored = values or {}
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
    return mass


def _plan(
    stream_channels: int,
    channels: Sequence[SpeakerChannel] | None,
    values: dict[str, ConfigValueType] | None = None,
    *,
    filters: list[DSPFilter] | None = None,
    with_subwoofer: bool = False,
    wire_channels: int | None = None,
    player_channels: Sequence[SpeakerChannel] | None = None,
    stereo_source: bool = False,
    sent_channels: int = 2,
    sample_rate: int = RATE,
) -> AudioOutputPlan:
    """
    Return the output plan of a speaker of a multi-channel player.

    :param stream_channels: Channel count of the stream of the player.
    :param channels: The channels the speaker plays, None for a speaker that plays all.
    :param values: The settings stored for the protocol of the player, by key.
    :param filters: The filters of the DSP of the player, None while its DSP is off.
    :param with_subwoofer: Whether the subwoofer of the player plays along.
    :param wire_channels: The channel count a speaker on one channel of a 5.1 or 7.1 stream
        is sent.
    :param player_channels: Every channel the player has a speaker for, None for all.
    :param stereo_source: Whether a 5.1 or 7.1 stream holds a mono or stereo source.
    :param sent_channels: Channel count of the audio the speaker is sent.
    :param sample_rate: Sample rate of the stream.
    """
    return StreamsAudio(cast("Any", _server(values, filters))).get_player_output_plan(
        "set-1",
        _pcm_format(stream_channels, sample_rate),
        _pcm_format(sent_channels, sample_rate),
        handoff_format=_pcm_format(sent_channels, sample_rate),
        channels=channels,
        wire_channels=wire_channels,
        player_channels=player_channels,
        with_subwoofer=with_subwoofer,
        stereo_source=stereo_source,
    )


def _play(
    params: Sequence[str | ComplexFilter], source: np.ndarray[Any, Any], sent_channels: int
) -> np.ndarray[Any, Any]:
    """
    Run float audio through the filters of a plan and return what the speaker is sent.

    :param params: The filters.
    :param source: The stream of the player, one column per channel.
    :param sent_channels: Channel count of the audio the speaker is sent.
    """
    args = get_ffmpeg_args(
        _pcm_format(source.shape[1]),
        _pcm_format(sent_channels),
        list(params),
        channel_conform=False,
    )
    sent = subprocess.run(  # noqa: S603
        args, input=source.astype("<f4").tobytes(), check=True, capture_output=True
    ).stdout
    return _to_frames(sent, sent_channels)


def _music() -> np.ndarray[Any, Any]:
    """Return two seconds of stereo noise with a bass tone on one side, below full scale."""
    noise = np.random.default_rng(11).standard_normal((2 * RATE, 2)) * 0.1
    noise[:, 1] += 0.3 * np.sin(2 * np.pi * 50 * np.arange(2 * RATE) / RATE)
    return noise.astype("<f4")


# --- a player that plays in a stereo stream


@pytest.mark.parametrize(
    ("values", "channel", "with_subwoofer", "filters", "source_channel", "alters_audio"),
    [
        pytest.param({}, C.FRONT_LEFT, False, ["pan=stereo|c0=FL|c1=FL"], None, False, id="left"),
        pytest.param({}, C.FRONT_RIGHT, False, ["pan=stereo|c0=FR|c1=FR"], None, False, id="right"),
        pytest.param({}, None, False, [], None, False, id="one speaker on left and right"),
        pytest.param(
            {},
            C.FRONT_LEFT,
            True,
            ["pan=stereo|c0=FL|c1=FL", HIGH_PASS_80, HIGH_PASS_80],
            None,
            True,
            id="left next to a subwoofer",
        ),
        pytest.param(
            {},
            C.FRONT_RIGHT,
            True,
            ["pan=stereo|c0=FR|c1=FR", HIGH_PASS_80, HIGH_PASS_80],
            None,
            True,
            id="right next to a subwoofer",
        ),
        pytest.param(
            {},
            None,
            True,
            [HIGH_PASS_80, HIGH_PASS_80],
            None,
            True,
            id="one speaker on left and right next to a subwoofer",
        ),
        pytest.param(
            {},
            C.FRONT_CENTER,
            True,
            [MONO_SUM, HIGH_PASS_80, HIGH_PASS_80],
            AudioChannel.ALL,
            True,
            id="centre next to a subwoofer",
        ),
        pytest.param(
            {},
            C.FRONT_CENTER,
            False,
            [MONO_SUM],
            AudioChannel.ALL,
            False,
            id="centre while the subwoofer is away",
        ),
        pytest.param(
            {},
            C.LFE,
            True,
            [MONO_SUM, LOW_PASS_80, LOW_PASS_80],
            AudioChannel.ALL,
            True,
            id="subwoofer",
        ),
        pytest.param(
            CROSSOVER_120,
            C.LFE,
            True,
            [MONO_SUM, LOW_PASS_120, LOW_PASS_120, "volume=-3dB"],
            AudioChannel.ALL,
            True,
            id="subwoofer at 120 Hz and -3 dB",
        ),
        pytest.param(
            CROSSOVER_120,
            C.FRONT_LEFT,
            True,
            ["pan=stereo|c0=FL|c1=FL", HIGH_PASS_120, HIGH_PASS_120],
            None,
            True,
            id="left at 120 Hz",
        ),
        pytest.param(
            FULL_RANGE,
            C.LFE,
            True,
            [MONO_SUM, LOW_PASS_80],
            AudioChannel.ALL,
            True,
            id="subwoofer next to main speakers at full range",
        ),
        pytest.param(
            FULL_RANGE,
            C.FRONT_LEFT,
            True,
            ["pan=stereo|c0=FL|c1=FL"],
            None,
            True,
            id="left at full range",
        ),
        pytest.param(
            OWN_CROSSOVER_QUIETER,
            C.LFE,
            True,
            [MONO_SUM, "volume=-4dB"],
            AudioChannel.ALL,
            True,
            id="subwoofer with a crossover of its own",
        ),
        pytest.param(
            OWN_CROSSOVER_QUIETER,
            C.FRONT_LEFT,
            True,
            ["pan=stereo|c0=FL|c1=FL", HIGH_PASS_80, HIGH_PASS_80],
            None,
            True,
            id="left next to a subwoofer with a crossover of its own",
        ),
    ],
)
def test_the_plan_of_a_speaker_in_a_stereo_stream_is_these_filters(
    values: dict[str, ConfigValueType],
    channel: SpeakerChannel | None,
    with_subwoofer: bool,
    filters: list[str],
    source_channel: AudioChannel | None,
    alters_audio: bool,
) -> None:
    """The DSP of the player, the channel of the speaker and its side of the crossover."""
    plan = _plan(
        2,
        None if channel is None else (channel,),
        values,
        filters=[GainFilter(enabled=True, gain=-2.0)],
        with_subwoofer=with_subwoofer,
    )

    assert plan.filter_params == [DSP_GAIN, *filters]
    assert plan.dsp_param_count == 1
    assert plan.output_details.source_channel == source_channel
    assert plan.alters_audio == alters_audio


@pytest.mark.parametrize(
    ("stream_channels", "sent_channels", "channel", "with_subwoofer", "filters"),
    [
        pytest.param(2, 1, C.FRONT_LEFT, False, ["pan=mono|c0=FL"], id="left, sent mono"),
        pytest.param(
            2,
            1,
            C.FRONT_RIGHT,
            True,
            ["pan=mono|c0=FR", HIGH_PASS_80, HIGH_PASS_80],
            id="right next to a subwoofer, sent mono",
        ),
        pytest.param(
            2,
            1,
            C.LFE,
            True,
            ["pan=mono|c0=0.5*FL+0.5*FR", LOW_PASS_80, LOW_PASS_80],
            id="subwoofer, sent mono",
        ),
        pytest.param(1, 2, C.FRONT_LEFT, False, [], id="left of a mono stream"),
        pytest.param(
            1, 2, C.FRONT_LEFT, True, [HIGH_PASS_80, HIGH_PASS_80], id="left of a mono stream, 2.1"
        ),
        pytest.param(
            1, 2, C.LFE, True, [LOW_PASS_80, LOW_PASS_80], id="subwoofer of a mono stream"
        ),
    ],
)
def test_the_plan_of_a_speaker_that_is_sent_or_plays_mono_is_these_filters(
    stream_channels: int,
    sent_channels: int,
    channel: SpeakerChannel,
    with_subwoofer: bool,
    filters: list[str],
) -> None:
    """A speaker that is sent one channel gets one, and a mono stream has no channel to pick."""
    plan = _plan(
        stream_channels, (channel,), with_subwoofer=with_subwoofer, sent_channels=sent_channels
    )

    assert plan.filter_params == filters
    assert plan.dsp_param_count == 0


def test_the_crossover_of_a_stereo_stream_follows_its_sample_rate() -> None:
    """The subwoofer of a stream at 44.1 kHz gets the low-pass of that rate."""
    plan = _plan(2, (C.LFE,), CROSSOVER_120, with_subwoofer=True, sample_rate=44100)

    low_pass = LOW_PASS_120_AT_44100
    assert plan.filter_params == [MONO_SUM, low_pass, low_pass, "volume=-3dB"]


@pytest.mark.parametrize("with_subwoofer", [False, True])
def test_a_speaker_on_both_channels_of_a_stereo_stream_plays_all_of_it(
    with_subwoofer: bool,
) -> None:
    """A speaker that is named with left and right plays as one that is named with nothing."""
    pair = _plan(2, (C.FRONT_LEFT, C.FRONT_RIGHT), with_subwoofer=with_subwoofer)

    assert pair.filter_params == _plan(2, None, with_subwoofer=with_subwoofer).filter_params
    assert pair.output_details.source_channel is None


# --- a player that plays in a 5.1 or 7.1 stream


def _bass_of_5_1(low_pass: str, mains: str = "0.5*FL+0.5*FR+0.5*FC+0.5*BL+0.5*BR") -> ComplexFilter:
    """
    Return the graph that puts what the subwoofer plays on the LFE channel of a 5.1 stream.

    :param low_pass: The low-pass of the bass of the main speakers, with a comma behind each
        section.
    :param mains: The main speakers whose bass it gets, as they are summed.
    """
    return ComplexFilter(
        body="[{in}]aformat=sample_fmts=fltp,asplit=2[{out}main][{out}mains];"
        "[{out}main]pan=5.1|FL=FL|FR=FR|FC=FC|LFE=1.58*LFE|BL=BL|BR=BR[{out}own];"
        f"[{{out}}mains]pan=mono|c0={mains},"
        f"{low_pass}pan=5.1|LFE=c0[{{out}}bass];"
        "[{out}own][{out}bass]amix=inputs=2:normalize=0:duration=first[{out}]"
    )


@pytest.mark.parametrize(
    ("stream_channels", "wire_channels", "pick", "bass_rule"),
    [
        pytest.param(
            6,
            None,
            "pan=mono|c0=LFE",
            "[{in}]aformat=sample_fmts=fltp,asplit=2[{out}main][{out}mains];"
            "[{out}main]pan=5.1|FL=FL|FR=FR|FC=FC|LFE=1.58*LFE|BL=BL|BR=BR[{out}own];"
            "[{out}mains]pan=mono|c0=0.5*FL+0.5*FR+0.5*FC+0.5*BL+0.5*BR,"
            f"{LOW_PASS_80},{LOW_PASS_80},pan=5.1|LFE=c0[{{out}}bass];"
            "[{out}own][{out}bass]amix=inputs=2:normalize=0:duration=first[{out}]",
            id="5.1, sent mono",
        ),
        pytest.param(
            8,
            2,
            "pan=stereo|c0=LFE|c1=LFE",
            "[{in}]aformat=sample_fmts=fltp,asplit=2[{out}main][{out}mains];"
            "[{out}main]pan=7.1|FL=FL|FR=FR|FC=FC|LFE=1.58*LFE|BL=BL|BR=BR|SL=SL|SR=SR[{out}own];"
            "[{out}mains]pan=mono|c0=0.5*FL+0.5*FR+0.5*FC+0.5*BL+0.5*BR+0.5*SL+0.5*SR,"
            f"{LOW_PASS_80},{LOW_PASS_80},pan=7.1|LFE=c0[{{out}}bass];"
            "[{out}own][{out}bass]amix=inputs=2:normalize=0:duration=first[{out}]",
            id="7.1, sent stereo",
        ),
    ],
)
def test_the_plan_of_the_subwoofer_in_a_5_1_or_7_1_stream_is_these_filters(
    stream_channels: int, wire_channels: int | None, pick: str, bass_rule: str
) -> None:
    """What the subwoofer plays, the DSP of the player, its channel, and the limiter last."""
    plan = _plan(
        stream_channels,
        (C.LFE,),
        filters=[GainFilter(enabled=True, gain=-2.0)],
        with_subwoofer=True,
        wire_channels=wire_channels,
        sent_channels=wire_channels or 1,
    )

    assert plan.filter_params == [ComplexFilter(body=bass_rule), DSP_GAIN, pick, LIMITER]
    assert plan.dsp_param_count == 2
    assert plan.output_details.source_channel == AudioChannel.ALL
    assert plan.alters_audio


@pytest.mark.parametrize(
    ("values", "low_pass", "level"),
    [
        pytest.param(
            CROSSOVER_120, f"{LOW_PASS_120},{LOW_PASS_120},", ["volume=-3dB"], id="120 Hz and -3 dB"
        ),
        pytest.param(FULL_RANGE, f"{LOW_PASS_80},", [], id="main speakers at full range"),
        pytest.param(OWN_CROSSOVER, f"{LOW_PASS_200},", [], id="own crossover"),
        pytest.param(
            {**OWN_CROSSOVER, **FULL_RANGE},
            f"{LOW_PASS_200},",
            [],
            id="own crossover, main speakers at full range",
        ),
        pytest.param(
            {CONF_SUBWOOFER_LEVEL: 3}, f"{LOW_PASS_80},{LOW_PASS_80},", [], id="a level above 0 dB"
        ),
    ],
)
def test_the_settings_of_the_subwoofer_set_what_it_plays_of_a_5_1_stream(
    values: dict[str, ConfigValueType], low_pass: str, level: list[str]
) -> None:
    """
    The crossover, the level and a crossover of its own shape the bass the subwoofer gets.

    A subwoofer with a crossover of its own gets the bass of the main speakers below 200 Hz.
    """
    plan = _plan(6, (C.LFE,), values, with_subwoofer=True)

    assert plan.filter_params == [_bass_of_5_1(low_pass), *level, "pan=mono|c0=LFE", LIMITER]


@pytest.mark.parametrize(
    ("values", "low_pass", "level"),
    [
        pytest.param({}, f"{LOW_PASS_80},{LOW_PASS_80},", [], id="the crossover"),
        pytest.param(FULL_RANGE, f"{LOW_PASS_80},", [], id="main speakers at full range"),
        pytest.param(OWN_CROSSOVER_QUIETER, "", ["volume=-4dB"], id="own crossover"),
    ],
)
def test_the_subwoofer_gets_the_bass_of_a_stereo_source_from_the_front_pair(
    values: dict[str, ConfigValueType], low_pass: str, level: list[str]
) -> None:
    """
    Of a mono or stereo source the subwoofer gets the front pair alone, by its settings.

    A subwoofer with a crossover of its own gets the full range of that pair.
    """
    plan = _plan(6, (C.LFE,), values, with_subwoofer=True, stereo_source=True)

    assert plan.filter_params == [
        _bass_of_5_1(low_pass, "0.5*FL+0.5*FR"),
        *level,
        "pan=mono|c0=LFE",
        LIMITER,
    ]


@pytest.mark.parametrize(
    ("stream_channels", "channels", "wire_channels", "mains", "pick"),
    [
        pytest.param(6, [C.FRONT_CENTER], None, "FL+FR+FC+BL+BR", "pan=mono|c0=FC", id="centre"),
        pytest.param(
            6,
            [C.SIDE_LEFT],
            2,
            "FL+FR+FC+BL+BR",
            "pan=stereo|c0=BL|c1=BL",
            id="side left of 5.1, sent stereo",
        ),
        pytest.param(
            8, [C.BACK_RIGHT], None, "FL+FR+FC+BL+BR+SL+SR", "pan=mono|c0=BR", id="rear right"
        ),
        pytest.param(
            8,
            [C.FRONT_LEFT, C.FRONT_RIGHT],
            None,
            "FL+FR+FC+BL+BR+SL+SR",
            "pan=stereo|c0=FL|c1=FR",
            id="one speaker on front left and right",
        ),
    ],
)
def test_the_plan_of_a_main_speaker_in_a_5_1_or_7_1_stream_is_these_filters(
    stream_channels: int,
    channels: list[SpeakerChannel],
    wire_channels: int | None,
    mains: str,
    pick: str,
) -> None:
    """Next to a subwoofer the high-pass, then the DSP of the player, then its channels."""
    gain: list[DSPFilter] = [GainFilter(enabled=True, gain=-2.0)]
    sent = wire_channels or len(channels)

    alone = _plan(stream_channels, channels, filters=gain, wire_channels=wire_channels)
    plan = _plan(
        stream_channels, channels, filters=gain, wire_channels=wire_channels, with_subwoofer=True
    )
    at_full_range = _plan(
        stream_channels, channels, FULL_RANGE, wire_channels=wire_channels, with_subwoofer=True
    )

    high_pass = f"{HIGH_PASS_80}:c={mains}"
    assert plan.filter_params == [high_pass, high_pass, DSP_GAIN, pick]
    assert plan.dsp_param_count == 3
    assert plan.alters_audio
    assert alone.filter_params == [DSP_GAIN, pick]
    assert not alone.alters_audio
    assert at_full_range.filter_params == [pick]
    # the subwoofer plays more than one channel of the stream, whatever its settings
    assert at_full_range.alters_audio
    for speaker in (alone, plan, at_full_range):
        assert speaker.output_details.source_channel is None
    assert _play(plan.filter_params, np.zeros((480, stream_channels)), sent).shape == (480, sent)


@pytest.mark.parametrize("stream_channels", [6, 8])
def test_a_speaker_of_a_5_1_or_7_1_stream_plays_no_bass_management_of_a_single_player(
    stream_channels: int,
) -> None:
    """The setting of a player that plays 5.1 or 7.1 itself does nothing for a speaker of a set."""
    stored: dict[str, ConfigValueType] = {CONF_BASS_MANAGEMENT: True}

    assert _plan(stream_channels, (C.FRONT_CENTER,), stored).filter_params == ["pan=mono|c0=FC"]
    assert len(_plan(stream_channels, None, stored).filter_params) == 4


@pytest.mark.parametrize("values", [{}, FULL_RANGE, OWN_CROSSOVER_QUIETER, CROSSOVER_120])
@pytest.mark.parametrize(
    "layout",
    [
        ChannelLayout.LAYOUT_3_1,
        ChannelLayout.LAYOUT_4_1,
        ChannelLayout.LAYOUT_5_1,
        ChannelLayout.LAYOUT_7_1,
    ],
)
def test_the_subwoofer_plays_a_stereo_item_as_the_subwoofer_of_a_2_1_player(
    layout: ChannelLayout, values: dict[str, ConfigValueType]
) -> None:
    """A stereo item on the front pair gives the subwoofer the signal of a stereo stream."""
    source = _music()
    stream_channels = get_layout_stream_channels(layout)
    assert stream_channels is not None
    of_a_stereo_stream = _play(
        _plan(2, (C.LFE,), values, with_subwoofer=True).filter_params, source, 2
    )

    plan = _plan(
        stream_channels,
        (C.LFE,),
        values,
        with_subwoofer=True,
        wire_channels=2,
        stereo_source=True,
    )
    played = _play(plan.filter_params, _into_layout(layout, source), 2)

    np.testing.assert_array_equal(played, of_a_stereo_stream)


@pytest.mark.parametrize("values", [{}, FULL_RANGE, OWN_CROSSOVER_QUIETER, CROSSOVER_120])
@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
@pytest.mark.parametrize(
    "layout",
    [
        ChannelLayout.LAYOUT_3_1,
        ChannelLayout.LAYOUT_4_1,
        ChannelLayout.LAYOUT_5_1,
        ChannelLayout.LAYOUT_7_1,
    ],
)
def test_the_subwoofer_plays_a_placed_stereo_item_no_louder_than_that_of_a_2_1_player(
    layout: ChannelLayout, stereo_sources: str, values: dict[str, ConfigValueType]
) -> None:
    """On all speakers or upmixed, a stereo item gives the subwoofer the bass of a stereo stream."""
    source = _music()
    stream_channels = get_layout_stream_channels(layout)
    assert stream_channels is not None
    of_a_stereo_stream = _play(
        _plan(2, (C.LFE,), values, with_subwoofer=True).filter_params, source, 2
    )

    plan = _plan(
        stream_channels,
        (C.LFE,),
        values,
        with_subwoofer=True,
        wire_channels=2,
        stereo_source=True,
    )
    played = _play(plan.filter_params, _into_layout(layout, source, stereo_sources), 2)

    assert _power(played, 20, 200) == pytest.approx(_power(of_a_stereo_stream, 20, 200), rel=0.02)
    assert np.abs(played[RATE:]).max() <= np.abs(of_a_stereo_stream[RATE:]).max() * 1.01


@pytest.mark.parametrize(
    ("layout", "stereo_sources", "least", "most"),
    [
        # the speakers of a side play the source at the power of one: 1/2 and 1/3 on the fronts
        pytest.param(ChannelLayout.LAYOUT_4_1, "all_speakers", 0.49, 0.51, id="4.1, all speakers"),
        pytest.param(ChannelLayout.LAYOUT_5_1, "all_speakers", 0.49, 0.51, id="5.1, all speakers"),
        pytest.param(ChannelLayout.LAYOUT_7_1, "all_speakers", 0.32, 0.34, id="7.1, all speakers"),
        pytest.param(ChannelLayout.LAYOUT_3_1, "upmix", 0.25, 1.0, id="3.1, upmix"),
        pytest.param(ChannelLayout.LAYOUT_4_1, "upmix", 0.25, 1.0, id="4.1, upmix"),
        pytest.param(ChannelLayout.LAYOUT_5_1, "upmix", 0.25, 1.0, id="5.1, upmix"),
        pytest.param(ChannelLayout.LAYOUT_7_1, "upmix", 0.25, 1.0, id="7.1, upmix"),
    ],
)
def test_a_subwoofer_with_its_own_crossover_gets_no_more_of_a_placed_stereo_item_than_of_a_stereo_stream(
    layout: ChannelLayout, stereo_sources: str, least: float, most: float
) -> None:
    """Above the bass it gets what the front pair plays, never the copies of every speaker."""
    source = _music()
    stream_channels = get_layout_stream_channels(layout)
    assert stream_channels is not None
    of_a_stereo_stream = _play(
        _plan(2, (C.LFE,), OWN_CROSSOVER, with_subwoofer=True).filter_params, source, 2
    )

    plan = _plan(
        stream_channels,
        (C.LFE,),
        OWN_CROSSOVER,
        with_subwoofer=True,
        wire_channels=2,
        stereo_source=True,
    )
    played = _play(plan.filter_params, _into_layout(layout, source, stereo_sources), 2)

    assert least < _power(played, 500, 8000) / _power(of_a_stereo_stream, 500, 8000) < most


@pytest.mark.parametrize(("level", "gain"), [(0, 1.0), (-6, 10 ** (-6 / 20)), (3, 1.0)])
@pytest.mark.parametrize("stream_channels", [6, 8])
def test_the_subwoofer_plays_the_lfe_of_the_audio_and_the_bass_of_the_main_speakers(
    stream_channels: int, level: int, gain: float
) -> None:
    """The LFE plays 10 dB above the bass of a main speaker, and its level turns both down."""
    source = speaker_tones(
        stream_channels, {"LFE": (50, 0.25), "SR": (40, 0.25), "FL": (1000, 0.25)}
    )
    plan = _plan(stream_channels, (C.LFE,), {CONF_SUBWOOFER_LEVEL: level}, with_subwoofer=True)

    played = _play(plan.filter_params, source, 1)

    assert played.shape == (len(source), 1)
    assert _level(played, 0, 50) == pytest.approx(0.25 * LFE_GAIN * gain, rel=0.003)
    assert _level(played, 0, 40) == pytest.approx(
        0.25 * BASS_GAIN * low_passed(40, 80) * gain, rel=0.003
    )
    assert _level(played, 0, 1000) < 0.25 * 1e-4


@pytest.mark.parametrize(
    ("values", "at_160", "at_1000"),
    [
        pytest.param({}, 1 / 17, 0.0, id="two sections at the crossover"),
        pytest.param(FULL_RANGE, 17**-0.5, 0.0064, id="one section at the crossover"),
        pytest.param(OWN_CROSSOVER, 1.4096**-0.5, 0.04, id="one section at 200 Hz"),
        pytest.param(
            {**OWN_CROSSOVER, **FULL_RANGE},
            1.4096**-0.5,
            0.04,
            id="one section at 200 Hz next to main speakers at full range",
        ),
    ],
)
def test_the_bass_of_the_main_speakers_reaches_the_subwoofer_through_its_low_pass(
    values: dict[str, ConfigValueType], at_160: float, at_1000: float
) -> None:
    """How much of a main speaker the subwoofer plays above the crossover, by its settings."""
    source = speaker_tones(6, {"FC": (160, 0.25), "FR": (1000, 0.25)})
    plan = _plan(6, (C.LFE,), values, with_subwoofer=True)

    played = _play(plan.filter_params, source, 1)

    assert _level(played, 0, 160) == pytest.approx(0.25 * BASS_GAIN * at_160, rel=0.005)
    assert _level(played, 0, 1000) == pytest.approx(0.25 * BASS_GAIN * at_1000, rel=0.02, abs=1e-5)


@pytest.mark.parametrize(
    ("values", "at_40", "at_1000"),
    [
        pytest.param({}, low_passed(40, 80), 0.0, id="through the crossover"),
        pytest.param(OWN_CROSSOVER, 1.0, 1.0, id="at its full range for a crossover of its own"),
    ],
)
@pytest.mark.parametrize("stream_channels", [6, 8])
def test_the_subwoofer_plays_the_front_pair_alone_of_a_stereo_source(
    stream_channels: int, values: dict[str, ConfigValueType], at_40: float, at_1000: float
) -> None:
    """What a placement puts on the other speakers of a stereo source is no bass to add."""
    source = speaker_tones(
        stream_channels,
        {
            "FL": (40, 0.25),
            "FR": (1000, 0.25),
            "FC": (60, 0.25),
            "SL": (50, 0.25),
            "SR": (2000, 0.25),
        },
    )
    plan = _plan(stream_channels, (C.LFE,), values, with_subwoofer=True, stereo_source=True)

    played = _play(plan.filter_params, source, 1)

    assert _level(played, 0, 40) == pytest.approx(0.25 * BASS_GAIN * at_40, rel=0.005)
    assert _level(played, 0, 1000) == pytest.approx(0.25 * BASS_GAIN * at_1000, rel=0.02, abs=1e-5)
    for elsewhere in (50, 60, 2000):
        assert _level(played, 0, elsewhere) < 0.25 * 1e-4


@pytest.mark.parametrize("stream_channels", [6, 8])
def test_the_subwoofer_is_sent_nothing_above_full_scale(stream_channels: int) -> None:
    """Loud bass on every channel passes full scale on the LFE, and the limiter holds it."""
    names = ["FL", "FR", "FC", "LFE", "SL", "SR", "BL", "BR"][:stream_channels]
    source = speaker_tones(stream_channels, dict.fromkeys(names, (20, 1.0)))
    plan = _plan(stream_channels, (C.LFE,), with_subwoofer=True)

    unlimited = _play(plan.filter_params[:-1], source, 1)
    played = _play(plan.filter_params, source, 1)

    assert plan.filter_params[-1] == LIMITER
    # the bass of five or seven speakers at half their level, and the LFE 10 dB above that
    assert np.abs(unlimited[RATE:]).max() > 3.5
    assert np.abs(played).max() <= 1.0
    assert np.abs(played[RATE:]).max() > 0.9
    assert played.shape == unlimited.shape


@pytest.mark.parametrize("frequency", [40, 80, 160])
@pytest.mark.parametrize(("stream_channels", "channel"), [(6, C.SIDE_LEFT), (8, C.BACK_LEFT)])
def test_the_subwoofer_and_a_main_speaker_add_up_to_the_source(
    stream_channels: int, channel: SpeakerChannel, frequency: int
) -> None:
    """What the high-pass takes off a main speaker is what the subwoofer plays of it."""
    name = "SL" if channel == C.SIDE_LEFT else "BL"
    source = speaker_tones(stream_channels, {name: (frequency, 0.5)})
    subwoofer = _plan(stream_channels, (C.LFE,), with_subwoofer=True, wire_channels=2)
    speaker = _plan(stream_channels, (channel,), with_subwoofer=True, wire_channels=2)

    from_the_subwoofer = _play(subwoofer.filter_params, source, 2)
    from_the_speaker = _play(speaker.filter_params, source, 2)

    # added with their phase, as the speaker and the subwoofer add up in the room
    summed = tone_phasor(from_the_speaker, "FL", frequency) + (
        tone_phasor(from_the_subwoofer, "FL", frequency) / BASS_GAIN
    )
    assert abs(summed) == pytest.approx(0.5, rel=0.003)
    assert abs(tone_phasor(from_the_subwoofer, "FL", frequency)) == pytest.approx(
        0.5 * BASS_GAIN * low_passed(frequency, 80), rel=0.003
    )
    np.testing.assert_array_equal(from_the_subwoofer[:, 0], from_the_subwoofer[:, 1])


def test_a_main_speaker_plays_its_channel_of_the_stream_sample_for_sample() -> None:
    """Without a subwoofer and a DSP each speaker is sent its channel as the stream holds it."""
    source = speaker_tones(6, {"FL": (300, 0.25), "FC": (500, 0.25), "SL": (700, 0.25)})

    centre = _play(_plan(6, (C.FRONT_CENTER,)).filter_params, source, 1)
    side_left = _play(_plan(6, (C.SIDE_LEFT,), wire_channels=2).filter_params, source, 2)

    np.testing.assert_array_equal(centre[:, 0], source[:, 2])
    np.testing.assert_array_equal(side_left[:, 0], source[:, 4])
    np.testing.assert_array_equal(side_left[:, 1], source[:, 4])


def _in_chain(fragment: ComplexFilter, chain: int, step: int) -> str:
    """
    Return the graph of a fragment as a step of one of the chains a plan runs side by side.

    :param fragment: The fragment.
    :param chain: The number of the chain.
    :param step: The number of the step, 0 for the first of the chain.
    """
    reads = f"{{out}}c{chain}s{step - 1}" if step else f"{{out}}c{chain}"
    return fragment.body.replace("{out}", f"{{out}}c{chain}s{step}").replace("{in}", reads)


def test_the_plan_of_a_speaker_on_the_lfe_and_a_main_channel_is_those_of_two_speakers() -> None:
    """
    A speaker on the centre and the LFE gets the plan of a main speaker and that of the subwoofer.

    Each reads the stream of the player, with every filter of its own, and fills its channel
    of what the speaker is sent.
    """
    gain: list[DSPFilter] = [GainFilter(enabled=True, gain=-2.0)]
    high_pass = f"{HIGH_PASS_120}:c=FL+FR+FC+BL+BR"

    plan = _plan(6, (C.FRONT_CENTER, C.LFE), CROSSOVER_120, filters=gain, with_subwoofer=True)
    at_full_range = _plan(6, (C.LFE, C.FRONT_CENTER), FULL_RANGE, with_subwoofer=True)

    assert plan.filter_params == [
        ComplexFilter(
            body=";".join(
                [
                    "[{in}]asplit=2[{out}c0][{out}c1]",
                    f"[{{out}}c0]{high_pass}[{{out}}c0s0]",
                    f"[{{out}}c0s0]{high_pass}[{{out}}c0s1]",
                    f"[{{out}}c0s1]{DSP_GAIN}[{{out}}c0s2]",
                    "[{out}c0s2]pan=mono|c0=FC[{out}c0s3]",
                    "[{out}c0s3]pan=stereo|c0=c0[{out}c0s4]",
                    _in_chain(_bass_of_5_1(f"{LOW_PASS_120},{LOW_PASS_120},"), 1, 0),
                    "[{out}c1s0]volume=-3dB[{out}c1s1]",
                    f"[{{out}}c1s1]{DSP_GAIN}[{{out}}c1s2]",
                    "[{out}c1s2]pan=mono|c0=LFE[{out}c1s3]",
                    f"[{{out}}c1s3]{LIMITER}[{{out}}c1s4]",
                    "[{out}c1s4]pan=stereo|c1=c0[{out}c1s5]",
                    "[{out}c0s4][{out}c1s5]amix=inputs=2:normalize=0:duration=first[{out}]",
                ]
            )
        )
    ]
    assert plan.dsp_param_count == 0
    assert plan.output_details.source_channel is None
    assert plan.output_details.dsp.filters == gain
    assert plan.alters_audio
    assert at_full_range.filter_params == [
        ComplexFilter(
            body=";".join(
                [
                    "[{in}]asplit=2[{out}c0][{out}c1]",
                    "[{out}c0]pan=mono|c0=FC[{out}c0s0]",
                    "[{out}c0s0]pan=stereo|c1=c0[{out}c0s1]",
                    _in_chain(_bass_of_5_1(f"{LOW_PASS_80},"), 1, 0),
                    "[{out}c1s0]pan=mono|c0=LFE[{out}c1s1]",
                    f"[{{out}}c1s1]{LIMITER}[{{out}}c1s2]",
                    "[{out}c1s2]pan=stereo|c0=c0[{out}c1s3]",
                    "[{out}c0s1][{out}c1s3]amix=inputs=2:normalize=0:duration=first[{out}]",
                ]
            )
        )
    ]


def _music_in(layout: ChannelLayout, stereo_sources: str | None) -> np.ndarray[Any, Any]:
    """
    Return two seconds of music in the stream of a layout.

    :param layout: The layout of the multi-channel player.
    :param stereo_sources: How the player places stereo music, None for music in 5.1 with a
        bass tone on its LFE and on one surround channel.
    """
    if stereo_sources is not None:
        return _into_layout(layout, _music(), stereo_sources)
    noise = np.random.default_rng(5).standard_normal((2 * RATE, 6)) * 0.05
    tones = speaker_tones(6, {"LFE": (35, 0.2), "SR": (60, 0.2), "FC": (45, 0.2)})
    return _into_layout(layout, (noise + tones).astype("<f4"))


@pytest.mark.parametrize(
    "values", [{}, FULL_RANGE, OWN_CROSSOVER, OWN_CROSSOVER_QUIETER, CROSSOVER_120]
)
@pytest.mark.parametrize("stereo_sources", ["front_speakers", "all_speakers", "upmix", None])
@pytest.mark.parametrize(
    "layout", [ChannelLayout.LAYOUT_3_1, ChannelLayout.LAYOUT_5_1, ChannelLayout.LAYOUT_7_1]
)
def test_a_speaker_on_the_lfe_and_the_centre_plays_what_two_speakers_would(
    layout: ChannelLayout, stereo_sources: str | None, values: dict[str, ConfigValueType]
) -> None:
    """
    Its LFE is what a subwoofer of its own is sent, its centre what a centre speaker is.

    For stereo music at each stereo upmix choice and for music in 5.1, at every setting of
    the crossover. The subwoofer is sent two channels here, which its limiter leaves as they
    are while the bass stays within full scale.
    """
    source = _music_in(layout, stereo_sources)
    stream_channels = source.shape[1]

    def played(channels: tuple[SpeakerChannel, ...]) -> np.ndarray[Any, Any]:
        plan = _plan(
            stream_channels,
            channels,
            values,
            with_subwoofer=True,
            wire_channels=2,
            stereo_source=stereo_sources is not None,
        )
        return _play(plan.filter_params, source, 2)

    both = played((C.FRONT_CENTER, C.LFE))
    subwoofer = played((C.LFE,))
    centre = played((C.FRONT_CENTER,))

    assert np.abs(subwoofer).max() > 0.01
    np.testing.assert_array_equal(both[:, 1], subwoofer[:, 0])
    np.testing.assert_array_equal(both[:, 0], centre[:, 0])


@pytest.mark.parametrize("stream_channels", [6, 8])
def test_the_limiter_of_a_speaker_on_the_lfe_and_the_centre_turns_the_lfe_alone_down(
    stream_channels: int,
) -> None:
    """Loud bass passes full scale on its LFE, which the limiter holds, and its centre plays on."""
    names = ["FL", "FR", "LFE", "SL", "SR", "BL", "BR"][: stream_channels - 1]
    source = speaker_tones(stream_channels, {**dict.fromkeys(names, (20, 1.0)), "FC": (1000, 0.9)})
    own_subwoofer = _plan(stream_channels, (C.LFE,), with_subwoofer=True).filter_params

    played = _play(
        _plan(stream_channels, (C.FRONT_CENTER, C.LFE), with_subwoofer=True).filter_params,
        source,
        2,
    )
    subwoofer = _play(own_subwoofer, source, 1)
    unlimited = _play(own_subwoofer[:-1], source, 1)
    centre = _play(
        _plan(stream_channels, (C.FRONT_CENTER,), with_subwoofer=True).filter_params, source, 1
    )

    # the centre is that of a speaker next to a subwoofer of its own, at its own level
    np.testing.assert_array_equal(played[:, 0], centre[:, 0])
    assert _level(played, 0, 1000) == pytest.approx(0.9, rel=0.003)
    assert np.abs(unlimited[RATE:]).max() > 3.0
    assert np.abs(played[:, 1]).max() <= 1.0
    assert np.abs(played[RATE:, 1]).max() > 0.9
    np.testing.assert_array_equal(played[:, 1], subwoofer[:, 0])


# a limiter of the DSP of the player works on all it is given together, an EQ on what the
# subwoofer and the centre play
DSP_LIMITER: list[DSPFilter] = [SafetyLimiterFilter(enabled=True)]
DSP_EQ: list[DSPFilter] = [
    _band(AudioChannel.LFE, 40.0, gain=-4.0),
    _band(AudioChannel.FC, 1000.0, gain=3.0),
    _band(AudioChannel.SL, 1000.0, gain=3.0),
]


@pytest.mark.parametrize("level", [0, -6])
@pytest.mark.parametrize(
    "filters", [DSP_LIMITER, DSP_EQ, [*DSP_EQ, *DSP_LIMITER]], ids=["limiter", "eq", "eq, limiter"]
)
@pytest.mark.parametrize(
    ("stream_channels", "channels"),
    [
        (6, (C.FRONT_CENTER, C.LFE)),
        (6, (C.LFE, C.SIDE_LEFT)),
        (8, (C.FRONT_CENTER, C.LFE)),
        (8, (C.LFE, C.SIDE_LEFT)),
    ],
    ids=["5.1 centre, lfe", "5.1 lfe, surround", "7.1 centre, lfe", "7.1 lfe, surround"],
)
def test_a_speaker_on_the_lfe_and_a_main_channel_plays_what_two_speakers_would_with_the_dsp_on(
    stream_channels: int,
    channels: tuple[SpeakerChannel, ...],
    filters: list[DSPFilter],
    level: int,
) -> None:
    """
    Each of its channels is, to the sample, what a speaker of its own on that channel is sent.

    With loud bass on the LFE and on the front pair, which a limiter of the DSP of the player
    turns down with everything it is given: the LFE of the music for a main speaker, and the
    bass of every speaker on top for the subwoofer. At two levels of the subwoofer.
    """
    main = next(channel for channel in channels if channel != C.LFE)
    name = "FC" if main == C.FRONT_CENTER else "SL"
    source = speaker_tones(
        stream_channels, {name: (1000, 0.25), "LFE": (40, 0.9), "FL": (40, 0.9), "FR": (55, 0.5)}
    )
    values: dict[str, ConfigValueType] = {CONF_SUBWOOFER_LEVEL: level}

    def played(speaker: tuple[SpeakerChannel, ...], dsp: list[DSPFilter] | None) -> Any:
        plan = _plan(stream_channels, speaker, values, filters=dsp, with_subwoofer=True)
        return _play(plan.filter_params, source, len(speaker))

    both = played(channels, filters)
    subwoofer = played((C.LFE,), filters)
    speaker = played((main,), filters)

    np.testing.assert_array_equal(both[:, channels.index(C.LFE)], subwoofer[:, 0])
    np.testing.assert_array_equal(both[:, channels.index(main)], speaker[:, 0])
    # the DSP changes what both of them play
    assert not np.array_equal(subwoofer, played((C.LFE,), None))
    assert not np.array_equal(speaker, played((main,), None))


def test_the_bass_of_a_speaker_on_the_lfe_and_the_centre_leaves_its_centre_at_its_level() -> None:
    """
    Loud bass on its LFE does not turn its centre down through a limiter of the player's DSP.

    Its centre plays at the level of a centre speaker next to a subwoofer of its own, whatever
    the level of the subwoofer, and its LFE at that of such a subwoofer.
    """
    source = speaker_tones(6, {"FC": (1000, 0.25), "LFE": (40, 0.7)})

    def level(
        speaker: tuple[SpeakerChannel, ...], channel: int, frequency: int, trim: int
    ) -> float:
        plan = _plan(
            6, speaker, {CONF_SUBWOOFER_LEVEL: trim}, filters=DSP_LIMITER, with_subwoofer=True
        )
        return _level(_play(plan.filter_params, source, len(speaker)), channel, frequency)

    for trim in (0, -6):
        centre = level((C.FRONT_CENTER,), 0, 1000, trim)
        assert centre == pytest.approx(0.25, rel=0.001)
        assert level((C.FRONT_CENTER, C.LFE), 0, 1000, trim) == pytest.approx(centre, rel=1e-6)
        assert level((C.FRONT_CENTER, C.LFE), 1, 40, trim) == pytest.approx(
            level((C.LFE,), 0, 40, trim), rel=1e-6
        )
    # the limiter of the DSP is at work on what the subwoofer plays
    assert level((C.LFE,), 0, 40, 0) < 0.7 * LFE_GAIN * 0.9


@pytest.mark.parametrize("stereo_sources", ["all_speakers", None])
@pytest.mark.parametrize("layout", [ChannelLayout.LAYOUT_5_1, ChannelLayout.LAYOUT_7_1])
def test_a_speaker_on_the_lfe_and_a_surround_channel_plays_what_two_speakers_would(
    layout: ChannelLayout, stereo_sources: str | None
) -> None:
    """Its LFE, sent first, is what a subwoofer of its own is sent, its surround what a speaker is."""
    source = _music_in(layout, stereo_sources)
    stream_channels = source.shape[1]

    def played(channels: tuple[SpeakerChannel, ...]) -> np.ndarray[Any, Any]:
        plan = _plan(
            stream_channels,
            channels,
            CROSSOVER_120,
            with_subwoofer=True,
            stereo_source=stereo_sources is not None,
        )
        return _play(plan.filter_params, source, len(channels))

    both = played((C.LFE, C.SIDE_RIGHT))
    subwoofer = played((C.LFE,))
    side_right = played((C.SIDE_RIGHT,))

    assert np.abs(subwoofer).max() > 0.01
    assert np.abs(side_right).max() > 0.01
    np.testing.assert_array_equal(both[:, 0], subwoofer[:, 0])
    np.testing.assert_array_equal(both[:, 1], side_right[:, 0])


def test_the_level_of_the_subwoofer_leaves_the_centre_of_its_speaker_as_it_is() -> None:
    """The subwoofer level turns the LFE of a speaker on the centre and the LFE down, alone."""
    source = speaker_tones(6, {"LFE": (50, 0.25), "FC": (1000, 0.25)})
    quieter: dict[str, ConfigValueType] = {CONF_SUBWOOFER_LEVEL: -6}

    played = _play(
        _plan(6, (C.FRONT_CENTER, C.LFE), quieter, with_subwoofer=True).filter_params, source, 2
    )

    assert _level(played, 1, 50) == pytest.approx(0.25 * LFE_GAIN * 10 ** (-6 / 20), rel=0.003)
    assert _level(played, 0, 1000) == pytest.approx(0.25, rel=0.003)


def test_the_dsp_of_the_player_works_on_what_each_speaker_plays() -> None:
    """A filter on a speaker changes that speaker alone, and one on the LFE the subwoofer."""
    source = speaker_tones(6, {"FL": (40, 0.5), "FC": (1000, 0.25)})
    cut: list[DSPFilter] = [_band(AudioChannel.LFE, 40.0, gain=-12.0)]

    subwoofer = _play(_plan(6, (C.LFE,), filters=cut, with_subwoofer=True).filter_params, source, 1)
    centre = _play(_plan(6, (C.FRONT_CENTER,), filters=cut).filter_params, source, 1)

    assert _level(subwoofer, 0, 40) == pytest.approx(
        0.5 * BASS_GAIN * low_passed(40, 80) * 10 ** (-12 / 20), rel=0.003
    )
    np.testing.assert_array_equal(centre[:, 0], source[:, 2])


def test_a_distance_of_the_subwoofer_delays_all_it_plays() -> None:
    """The bass of the main speakers and the LFE of the audio arrive later by the same delay."""
    source = speaker_tones(6, {"FL": (40, 0.5), "LFE": (55, 0.25)})
    # a subwoofer one metre nearer than the front left plays 140 samples later at 48 kHz
    distances: list[DSPFilter] = [
        SpeakerDistanceFilter(enabled=True, distances={AudioChannel.FL: 3.0, AudioChannel.LFE: 2.0})
    ]
    plain = _play(_plan(6, (C.LFE,), with_subwoofer=True).filter_params, source, 1)

    delayed = _play(
        _plan(6, (C.LFE,), filters=distances, with_subwoofer=True).filter_params, source, 1
    )

    assert not delayed[:140].any()
    np.testing.assert_array_equal(delayed[140:], plain)


def test_a_distance_of_a_speaker_the_player_no_longer_has_delays_no_other() -> None:
    """A player that lost its centre keeps that distance stored, and waits for it no more."""
    source = speaker_tones(6, {"FL": (40, 0.5), "LFE": (55, 0.25)})
    # the centre was the farthest: with it the front left waits 420 samples at 48 kHz and
    # the subwoofer 560, without it the front left is the farthest and the subwoofer waits 140
    distances: list[DSPFilter] = [
        SpeakerDistanceFilter(
            enabled=True,
            distances={AudioChannel.FC: 6.0, AudioChannel.FL: 3.0, AudioChannel.LFE: 2.0},
        )
    ]
    speakers = (C.FRONT_LEFT, C.FRONT_RIGHT, C.LFE, C.SIDE_LEFT, C.SIDE_RIGHT)
    plain = _play(_plan(6, (C.LFE,), with_subwoofer=True).filter_params, source, 1)

    subwoofer = _plan(6, (C.LFE,), filters=distances, with_subwoofer=True, player_channels=speakers)
    front_left = _plan(
        6, (C.FRONT_LEFT,), filters=distances, wire_channels=1, player_channels=speakers
    )

    assert subwoofer.output_details.dsp.speaker_delays_ms == {AudioChannel.LFE: 2.92}
    delayed = _play(subwoofer.filter_params, source, 1)
    assert not delayed[:140].any()
    np.testing.assert_array_equal(delayed[140:], plain)
    # the delay of the subwoofer makes the stream of every speaker that much longer
    undelayed = _play(front_left.filter_params, source, 1)[: len(source), 0]
    np.testing.assert_array_equal(undelayed, source[:, 0])


def test_a_speaker_on_the_lfe_and_a_main_channel_waits_for_the_speakers_of_its_player() -> None:
    """
    A 4.1 player that lost its centre keeps that distance stored, and neither channel waits for it.

    The front left of the speaker is the farthest, so it plays at once, and its LFE waits for it.
    """
    source = speaker_tones(6, {"FL": (300, 0.25), "LFE": (55, 0.25)})
    # with the centre the front left would wait 420 samples at 48 kHz and the LFE 560
    distances: list[DSPFilter] = [
        SpeakerDistanceFilter(
            enabled=True,
            distances={AudioChannel.FC: 6.0, AudioChannel.FL: 3.0, AudioChannel.LFE: 2.0},
        )
    ]
    speakers = (C.FRONT_LEFT, C.FRONT_RIGHT, C.LFE, C.SIDE_LEFT, C.SIDE_RIGHT)
    channels = (C.FRONT_LEFT, C.LFE)
    plain = _play(_plan(6, channels, with_subwoofer=True).filter_params, source, 2)

    plan = _plan(6, channels, filters=distances, with_subwoofer=True, player_channels=speakers)

    assert plan.output_details.dsp.speaker_delays_ms == {AudioChannel.LFE: 2.92}
    delayed = _play(plan.filter_params, source, 2)
    np.testing.assert_array_equal(delayed[: len(plain), 0], plain[:, 0])
    assert not delayed[:140, 1].any()
    np.testing.assert_array_equal(delayed[140:, 1], plain[:, 1])


def test_a_speaker_on_the_lfe_and_a_main_channel_reports_once_for_its_player() -> None:
    """
    Its two plans give one entry in the playback details, that of its main channel.

    A plan that no stream has taken yet gives none.
    """
    mass = _server()
    published = mass.streams.audio_processing.update_output
    get_plan = partial(
        StreamsAudio(cast("Any", mass)).get_player_output_plan,
        "set-1",
        _pcm_format(6),
        _pcm_format(2),
        channels=(C.FRONT_CENTER, C.LFE),
        with_subwoofer=True,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    get_plan(publish=False)
    published.assert_not_called()

    plan = get_plan()

    published.assert_called_once()
    assert published.call_args.args[0] == "set-1"
    assert published.call_args.args[1].output_details == plan.output_details
    assert published.call_args.kwargs == {
        "shared_player_ids": None,
        "queue_id": "queue-1",
        "session_id": "session-1",
        "queue_item_id": "item-1",
    }


def test_every_stored_distance_counts_for_a_player_that_names_no_speakers() -> None:
    """A single player plays every channel of its stream, so each stored distance counts."""
    distances: list[DSPFilter] = [
        SpeakerDistanceFilter(
            enabled=True,
            distances={AudioChannel.FC: 6.0, AudioChannel.FL: 3.0, AudioChannel.LFE: 2.0},
        )
    ]

    plan = _plan(6, None, filters=distances, sent_channels=6)

    assert plan.output_details.dsp.speaker_delays_ms == {
        AudioChannel.FL: 8.75,
        AudioChannel.LFE: 11.67,
    }
