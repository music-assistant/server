"""
The bass of the main speakers on the LFE channel of a 5.1 or 7.1 stream, and its limiter.

The tests play tones through FFmpeg and measure each channel of the output: the LFE channel
changes, every main speaker passes bit for bit.
"""

from __future__ import annotations

import subprocess
from typing import Any

import numpy as np
import pytest

from music_assistant.helpers.dsp import (
    STREAM_SPEAKERS,
    ComplexFilter,
    bass_to_lfe_filter,
    lfe_limiter_filter,
)
from music_assistant.helpers.ffmpeg import _build_filtergraph_args, get_ffmpeg_channel_args
from tests.controllers.streams.multi_channel_rig import RATE
from tests.helpers.test_dsp_multi_channel import _assert_others_untouched, _format, _render

# a main speaker plays on the LFE 10 dB lower
BASS_GAIN = 10 ** (-10 / 20)
MAIN_SPEAKERS = [
    (channels, speaker)
    for channels in (6, 8)
    for speaker in STREAM_SPEAKERS[channels]
    if speaker != "LFE"
]


def speaker_tones(
    channels: int, tones: dict[str, tuple[int, float]], seconds: int = 2
) -> np.ndarray[Any, Any]:
    """
    Return float frames with one tone on each of the named speakers and silence on the others.

    :param channels: The channel count of the audio.
    :param tones: The frequency in Hz and the level of the tone, by speaker.
    :param seconds: Length of the audio.
    """
    frames = np.zeros((seconds * RATE, channels))
    time = np.arange(seconds * RATE) / RATE
    for speaker, (frequency, level) in tones.items():
        index = STREAM_SPEAKERS[channels].index(speaker)
        frames[:, index] = level * np.sin(2 * np.pi * frequency * time)
    return frames.astype("<f4")


def tone_phasor(frames: np.ndarray[Any, Any], speaker: str, frequency: int) -> complex:
    """
    Return the level and phase of a tone on a speaker, measured over the second second of the audio.

    :param frames: The audio, of at least two seconds.
    :param speaker: The speaker to measure.
    :param frequency: The frequency of the tone in whole Hz.
    """
    part = frames[RATE : 2 * RATE, STREAM_SPEAKERS[frames.shape[1]].index(speaker)]
    assert len(part) == RATE, "the audio is too short"
    return complex(np.fft.rfft(part.astype("d"))[frequency] * 2 / RATE)


def tone_level(frames: np.ndarray[Any, Any], speaker: str, frequency: int) -> float:
    """
    Return the level of a tone on a speaker, measured over the second second of the audio.

    :param frames: The audio, of at least two seconds.
    :param speaker: The speaker to measure.
    :param frequency: The frequency of the tone in whole Hz.
    """
    return abs(tone_phasor(frames, speaker, frequency))


def low_passed(frequency: int, crossover: int) -> float:
    """Return the gain of a Linkwitz-Riley low-pass of 24 dB per octave at a frequency."""
    return 1 / (1 + (frequency / crossover) ** 4)


def render_integer(
    params: list[str | ComplexFilter], samples: np.ndarray[Any, Any], bit_depth: int
) -> np.ndarray[Any, Any]:
    """
    Run integer PCM through filters and return the output frames in float.

    :param params: The filters.
    :param samples: The integer samples, one column per channel.
    :param bit_depth: The bit depth the samples are in: 16 or 24.
    """
    channels = samples.shape[1]
    if bit_depth == 16:
        pcm = samples.astype("<i2").tobytes()
    else:
        pcm = samples.astype("<i4").view("u1").reshape(-1, 4)[:, :3].tobytes()
    input_args, filter_args = _build_filtergraph_args(params)
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        f"s{bit_depth}le",
        "-ar",
        str(RATE),
        *get_ffmpeg_channel_args(_format(channels)),
        "-i",
        "pipe:0",
        *input_args,
        *filter_args,
        "-f",
        "f32le",
        "pipe:1",
    ]
    result = subprocess.run(command, input=pcm, capture_output=True, check=False)  # noqa: S603
    assert result.returncode == 0, result.stderr.decode()[-2000:]
    return np.frombuffer(result.stdout, "<f4").reshape(-1, channels)


@pytest.mark.parametrize(("channels", "speaker"), MAIN_SPEAKERS)
def test_the_bass_of_a_main_speaker_plays_on_the_lfe(channels: int, speaker: str) -> None:
    """Each main speaker adds its bass to the LFE 10 dB lower, next to the audio of the LFE."""
    source = speaker_tones(channels, {speaker: (40, 0.5), "LFE": (60, 0.25)})

    output = _render([bass_to_lfe_filter(_format(channels), 80)], channels, source.tobytes())

    _assert_others_untouched(source, output, {"LFE"})
    assert tone_level(output, "LFE", 40) == pytest.approx(
        0.5 * BASS_GAIN * low_passed(40, 80), rel=0.003
    )
    assert tone_level(output, "LFE", 60) == pytest.approx(0.25, rel=0.0001)


@pytest.mark.parametrize(
    ("crossover", "frequency"), [(40, 80), (80, 80), (120, 60), (160, 80), (200, 100)]
)
def test_the_crossover_frequency_sets_what_reaches_the_lfe(crossover: int, frequency: int) -> None:
    """A tone reaches the LFE as far as the low-pass of the crossover frequency lets it."""
    source = speaker_tones(6, {"FC": (frequency, 0.5)})

    output = _render([bass_to_lfe_filter(_format(6), crossover)], 6, source.tobytes())

    assert tone_level(output, "LFE", frequency) == pytest.approx(
        0.5 * BASS_GAIN * low_passed(frequency, crossover), rel=0.003
    )


@pytest.mark.parametrize("bit_depth", [16, 24])
@pytest.mark.parametrize("channels", [6, 8])
def test_the_bass_of_integer_samples_sums_as_in_float(channels: int, bit_depth: int) -> None:
    """Loud bass on every main speaker reaches the LFE over full scale, as float audio does."""
    main_speakers = [speaker for speaker in STREAM_SPEAKERS[channels] if speaker != "LFE"]
    full_scale = 2 ** (bit_depth - 1)
    samples = np.round(
        speaker_tones(channels, dict.fromkeys(main_speakers, (40, 0.9))) * full_scale
    ).astype("<i4")
    # the same audio in float, sample for sample
    source = (samples / full_scale).astype("<f4")
    params: list[str | ComplexFilter] = [bass_to_lfe_filter(_format(channels), 80)]

    in_float = _render(params, channels, source.tobytes())
    output = render_integer(params, samples, bit_depth)

    assert np.abs(in_float[:, STREAM_SPEAKERS[channels].index("LFE")]).max() > 1.0
    assert tone_level(output, "LFE", 40) == pytest.approx(tone_level(in_float, "LFE", 40))
    assert np.array_equal(output, in_float)


@pytest.mark.parametrize("channels", [6, 8])
def test_the_lfe_is_no_part_of_the_bass_it_gets(channels: int) -> None:
    """With silent main speakers the LFE passes bit for bit, and a silent stream stays silent."""
    params: list[str | ComplexFilter] = [bass_to_lfe_filter(_format(channels), 80)]
    source = speaker_tones(channels, {"LFE": (40, 0.5)})

    assert np.array_equal(_render(params, channels, source.tobytes()), source)
    silence = np.zeros((RATE, channels), "<f4")
    assert np.array_equal(_render(params, channels, silence.tobytes()), silence)


@pytest.mark.parametrize("channels", [6, 8])
def test_the_bass_starts_at_the_frame_of_its_source(channels: int) -> None:
    """The bass of a main speaker reaches the LFE without a delay, in a stream of the same length."""
    source = np.zeros((RATE, channels), "<f4")
    source[1000, 0] = 0.5
    lfe = STREAM_SPEAKERS[channels].index("LFE")

    output = _render([bass_to_lfe_filter(_format(channels), 80)], channels, source.tobytes())

    _assert_others_untouched(source, output, {"LFE"})
    assert not output[:1000, lfe].any()
    assert output[1000, lfe] != 0


@pytest.mark.parametrize(("channels", "peak"), [(6, 1.840), (8, 2.361)])
def test_the_limiter_holds_the_bass_of_every_speaker_together(channels: int, peak: float) -> None:
    """Every speaker at full scale takes the LFE over full scale, which its limiter takes off."""
    audio_format = _format(channels)
    source = speaker_tones(channels, dict.fromkeys(STREAM_SPEAKERS[channels], (40, 1.0)))
    lfe = STREAM_SPEAKERS[channels].index("LFE")
    params: list[str | ComplexFilter] = [
        bass_to_lfe_filter(audio_format, 80),
        lfe_limiter_filter(audio_format),
    ]

    unlimited = _render(params[:1], channels, source.tobytes())
    output = _render(params, channels, source.tobytes())

    assert np.abs(unlimited[:, lfe]).max() == pytest.approx(peak, abs=0.002)
    _assert_others_untouched(source, output, {"LFE"})
    assert np.abs(output[:, lfe]).max() <= 1.0
    # turned down, not cut off: the tone still plays as loud as the LFE can play it
    assert tone_level(output, "LFE", 40) > 0.9


@pytest.mark.parametrize("channels", [6, 8])
def test_the_limiter_passes_a_stream_below_full_scale_bit_for_bit(channels: int) -> None:
    """While the LFE stays below full scale every channel passes as it is, the LFE too."""
    source = speaker_tones(
        channels,
        {
            speaker: (40 + 20 * index, 0.25)
            for index, speaker in enumerate(STREAM_SPEAKERS[channels])
        },
    )
    source[1000, STREAM_SPEAKERS[channels].index("LFE")] = 0.9

    output = _render([lfe_limiter_filter(_format(channels))], channels, source.tobytes())

    assert np.array_equal(output, source)


@pytest.mark.parametrize("channels", [6, 8])
def test_the_limiter_turns_down_the_lfe_alone(channels: int) -> None:
    """A main speaker over full scale passes as it is, next to an LFE that is held at full scale."""
    source = speaker_tones(channels, {"FL": (300, 1.5), "LFE": (40, 2.0)})
    lfe = STREAM_SPEAKERS[channels].index("LFE")

    output = _render([lfe_limiter_filter(_format(channels))], channels, source.tobytes())

    _assert_others_untouched(source, output, {"LFE"})
    assert np.abs(output[:, lfe]).max() <= 1.0


LOW_PASS_80 = (
    "biquad=b0=2.7415317243928428e-05:b1=5.4830634487856855e-05:b2=2.7415317243928428e-05"
    ":a0=1.007404669559719:a1=-1.9998903387310243:a2=0.992595330440281"
)
LOW_PASS_120_AT_44100 = (
    "biquad=b0=7.307595159300462e-05:b1=0.00014615190318600924:b2=7.307595159300462e-05"
    ":a0=1.0120888884102957:a1=-1.999707696193628:a2=0.9879111115897042"
)


@pytest.mark.parametrize(
    ("channels", "sample_rate", "frequency", "low_pass", "layout", "bass"),
    [
        (6, RATE, 80, LOW_PASS_80, "5.1", "0.316*FL+0.316*FR+0.316*FC+0.316*BL+0.316*BR"),
        (
            8,
            44100,
            120,
            LOW_PASS_120_AT_44100,
            "7.1",
            "0.316*FL+0.316*FR+0.316*FC+0.316*BL+0.316*BR+0.316*SL+0.316*SR",
        ),
    ],
)
def test_the_bass_of_the_main_speakers_is_this_graph(
    channels: int, sample_rate: int, frequency: int, low_pass: str, layout: str, bass: str
) -> None:
    """The fragment of a player that plays 5.1 or 7.1 itself, to the character."""
    assert bass_to_lfe_filter(_format(channels, sample_rate), frequency) == ComplexFilter(
        body="[{in}]aformat=sample_fmts=fltp,asplit=2[{out}main][{out}mains];"
        f"[{{out}}mains]pan=mono|c0={bass},{low_pass},{low_pass},pan={layout}|LFE=c0[{{out}}bass];"
        "[{out}main][{out}bass]amix=inputs=2:normalize=0:duration=first[{out}]"
    )


@pytest.mark.parametrize("sections", [0, 1, 2])
def test_the_gains_and_the_sections_of_the_bass_are_this_graph(sections: int) -> None:
    """A gain on the LFE of the audio adds one step, each section one low-pass."""
    low_pass = f"{LOW_PASS_80}," * sections

    fragment = bass_to_lfe_filter(_format(6), 80, bass_gain=0.5, lfe_gain=1.58, sections=sections)

    assert fragment == ComplexFilter(
        body="[{in}]aformat=sample_fmts=fltp,asplit=2[{out}main][{out}mains];"
        "[{out}main]pan=5.1|FL=FL|FR=FR|FC=FC|LFE=1.58*LFE|BL=BL|BR=BR[{out}own];"
        "[{out}mains]pan=mono|c0=0.5*FL+0.5*FR+0.5*FC+0.5*BL+0.5*BR,"
        f"{low_pass}pan=5.1|LFE=c0[{{out}}bass];"
        "[{out}own][{out}bass]amix=inputs=2:normalize=0:duration=first[{out}]"
    )


@pytest.mark.parametrize(("channels", "layout"), [(6, "5.1"), (8, "7.1")])
def test_the_bass_of_the_front_pair_alone_is_this_graph(channels: int, layout: str) -> None:
    """Asked for the front pair alone, the LFE gets the bass of no other speaker."""
    source = speaker_tones(channels, {"FR": (40, 0.25), "FC": (50, 0.25), "SL": (60, 0.25)})

    fragment = bass_to_lfe_filter(_format(channels), 80, front_pair_only=True)
    output = _render([fragment], channels, source.tobytes())

    assert fragment == ComplexFilter(
        body="[{in}]aformat=sample_fmts=fltp,asplit=2[{out}main][{out}mains];"
        "[{out}mains]pan=mono|c0=0.316*FL+0.316*FR,"
        f"{LOW_PASS_80},{LOW_PASS_80},pan={layout}|LFE=c0[{{out}}bass];"
        "[{out}main][{out}bass]amix=inputs=2:normalize=0:duration=first[{out}]"
    )
    assert tone_level(output, "LFE", 40) == pytest.approx(
        0.25 * BASS_GAIN * low_passed(40, 80), rel=0.003
    )
    assert tone_level(output, "LFE", 50) < 0.25 * 1e-4
    assert tone_level(output, "LFE", 60) < 0.25 * 1e-4
    _assert_others_untouched(source, output, {"LFE"})


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize(
    ("sections", "passed"),
    [
        pytest.param(2, 1 / (1 + (160 / 80) ** 4), id="two sections"),
        pytest.param(1, (1 + (160 / 80) ** 4) ** -0.5, id="one section"),
        pytest.param(0, 1.0, id="the full range"),
    ],
)
def test_the_lfe_gets_its_own_audio_and_the_bass_at_their_gains(
    channels: int, sections: int, passed: float
) -> None:
    """The LFE of the audio and the bass of a main speaker each play at the gain given."""
    source = speaker_tones(channels, {"LFE": (50, 0.25), "FC": (160, 0.25), "FL": (300, 0.1)})
    fragment = bass_to_lfe_filter(
        _format(channels), 80, bass_gain=0.5, lfe_gain=1.58, sections=sections
    )

    output = _render([fragment], channels, source.tobytes())

    assert output.shape == source.shape
    assert tone_level(output, "LFE", 50) == pytest.approx(0.25 * 1.58, rel=0.003)
    assert tone_level(output, "LFE", 160) == pytest.approx(0.25 * 0.5 * passed, rel=0.003)
    _assert_others_untouched(source, output, {"LFE"})
