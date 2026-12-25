"""Tests for the placement of a mono or stereo source in a 5.1 or 7.1 stream, through FFmpeg."""

from __future__ import annotations

import subprocess
from typing import Any

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.helpers.dsp import ComplexFilter
from music_assistant.helpers.ffmpeg import (
    get_ffmpeg_args,
    get_ffmpeg_stereo_source_filter,
    get_lead_in_gain_filters,
    get_stereo_source_lead_in,
)
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    RATE,
    TONES,
    channel_tones,
)

LEFT, RIGHT = TONES[0], TONES[1]
# the speakers of each side of a layout, by channel index in FLAC order
LEFT_SPEAKERS = {6: (0, 4), 8: (0, 4, 6)}
RIGHT_SPEAKERS = {6: (1, 5), 8: (1, 5, 7)}
CENTRE, LFE = 2, 3
# where the placement splits a source, and a tone well below and well above it for each side
SPLIT = 250
BELOW, ABOVE = (60, 90), (2000, 3000)
# what the upmix adds to the part above the split
MAKE_UP = 10 ** (2 / 20)
# how far the level of the upmix in the room lies from that of its source, in dB
UPMIX_LEVEL_BAND = 1.1
PLACEMENTS = ["all_speakers", "upmix"]
_SAMPLE_TYPES = {16: ContentType.PCM_S16LE, 24: ContentType.PCM_S24LE, 32: ContentType.PCM_F32LE}


def _pcm_format(channels: int, sample_rate: int = RATE, bit_depth: int = 32) -> AudioFormat:
    """Return PCM of a channel count: float, or integers of 16 or 24 bits."""
    return AudioFormat(
        content_type=_SAMPLE_TYPES[bit_depth],
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        channels=channels,
    )


def _to_pcm(frames: np.ndarray[Any, Any], bit_depth: int) -> bytes:
    """Return frames as float PCM, or as integer PCM of 16 or 24 bits."""
    if bit_depth == 32:
        return frames.astype("<f4").tobytes()
    samples: np.ndarray[Any, Any] = np.round(frames * 2 ** (bit_depth - 1)).astype("<i4")
    if bit_depth == 16:
        return samples.astype("<i2").tobytes()
    return samples.reshape(-1, 1).view("u1").reshape(-1, 4)[:, :3].tobytes()


def _to_frames(pcm: bytes, channels: int, bit_depth: int = 32) -> np.ndarray[Any, Any]:
    """Return PCM as an array of frames, integers scaled to full scale."""
    if bit_depth == 32:
        return np.frombuffer(pcm, "<f4").reshape(-1, channels)
    if bit_depth == 16:
        return np.frombuffer(pcm, "<i2").reshape(-1, channels) / 2**15
    samples = np.frombuffer(pcm, "u1").reshape(-1, 3).astype("<i4")
    high: np.ndarray[Any, Any] = samples[:, 2].astype("i1").astype("<i4")
    signed: np.ndarray[Any, Any] = samples[:, 0] | (samples[:, 1] << 8) | (high << 16)
    return signed.reshape(-1, channels) / 2**23


def _place(
    stereo_sources: str,
    frames: np.ndarray[Any, Any],
    output_channels: int,
    sample_rate: int = RATE,
    bit_depth: int = 32,
    lead_in: int = 0,
) -> np.ndarray[Any, Any]:
    """
    Run audio through FFmpeg with the arguments a read of an item builds, and return the result.

    :param stereo_sources: The stereo sources choice.
    :param frames: The source, one column per channel.
    :param output_channels: Channel count of the stream.
    :param sample_rate: Sample rate of the source and of the stream.
    :param bit_depth: 32 for a float source and stream, 16 or 24 for integer ones.
    :param lead_in: The number of frames the source starts ahead of the read, which the read
        cuts from the placed audio.
    """
    input_channels = frames.shape[1]
    placement = get_ffmpeg_stereo_source_filter(stereo_sources, input_channels, output_channels)
    filters: list[Any] = [placement] if placement else []
    if lead_in:
        filters.append(f"atrim=start_sample={lead_in}")
    args = get_ffmpeg_args(
        _pcm_format(input_channels, sample_rate, bit_depth),
        _pcm_format(output_channels, sample_rate, bit_depth),
        filters,
        channel_conform=placement is None,
    )
    placed = subprocess.run(  # noqa: S603
        args, input=_to_pcm(frames, bit_depth), check=True, capture_output=True
    ).stdout
    return _to_frames(placed, output_channels, bit_depth)


def _tones(*frequencies: int, seconds: int = 2, level: float = LEVEL) -> np.ndarray[Any, Any]:
    """Return one channel that holds tones, each at the same level."""
    time = np.arange(seconds * RATE) / RATE
    return np.asarray(
        np.sum([level * np.sin(2 * np.pi * tone * time) for tone in frequencies], axis=0)
    )


def _source(channels: int, *, both: bool = True) -> np.ndarray[Any, Any]:
    """
    Return a mono or stereo source with a tone below and a tone above the split on each side.

    :param channels: 1 for a mono source, 2 for a stereo one with other tones on each side.
    :param both: False to leave the right side of a stereo source silent.
    """
    left = _tones(BELOW[0], ABOVE[0])
    if channels == 1:
        return left.reshape(-1, 1)
    return np.stack([left, _tones(BELOW[1], ABOVE[1]) if both else np.zeros_like(left)], axis=1)


def _level(frames: np.ndarray[Any, Any], channel: int, frequency: int) -> float:
    """Return the level of a tone on a channel, measured over the second second of the audio."""
    part = frames[RATE : 2 * RATE, channel]
    assert len(part) == RATE, "the audio is too short"
    return float(abs(np.fft.rfft(part.astype("d"))[frequency]) * 2 / RATE)


def _power(frames: np.ndarray[Any, Any], low: int, high: int) -> float:
    """Return the power of all speakers together between two frequencies, over the same second."""
    spectrum = np.abs(np.fft.rfft(frames[RATE : 2 * RATE].astype("d"), axis=0)) ** 2
    return float(spectrum[low:high].sum())


def _decibel(ratio: float) -> float:
    """Return a ratio of powers in dB."""
    return float(10 * np.log10(ratio))


def _low(frequency: int) -> float:
    """Return the share of a tone that stays on the front pair, below the split."""
    return 1 / (1 + (frequency / SPLIT) ** 4)


def _sides(output_channels: int, source_channels: int) -> list[tuple[int, tuple[int, ...]]]:
    """Return the side of the source (0 left, 1 right) with the speakers it plays on."""
    left, right = LEFT_SPEAKERS[output_channels], RIGHT_SPEAKERS[output_channels]
    if source_channels == 1:
        return [(0, left), (0, right)]
    return [(0, left), (1, right)]


@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("output_channels", [6, 8])
def test_all_speakers_keeps_the_bass_in_front_and_shares_the_rest_over_each_side(
    output_channels: int, source_channels: int
) -> None:
    """Below the split a side plays on its front speaker, above it at one level on every speaker."""
    placed = _place("all_speakers", _source(source_channels), output_channels)

    share = len(LEFT_SPEAKERS[output_channels]) ** -0.5
    for side, (front, *others) in _sides(output_channels, source_channels):
        for tone in (BELOW[side], ABOVE[side]):
            above = share * (1 - _low(tone))
            assert _level(placed, front, tone) == pytest.approx(
                LEVEL * (_low(tone) + above), rel=0.005
            ), (front, tone)
            for speaker in others:
                assert _level(placed, speaker, tone) == pytest.approx(
                    LEVEL * above, rel=0.005, abs=LEVEL / 10000
                ), (speaker, tone)
        if source_channels == 2:
            # nothing of the other side
            for speaker in (front, *others):
                assert _level(placed, speaker, ABOVE[1 - side]) < LEVEL / 10000, speaker
    # centre and LFE are silent, not just free of the tones
    assert not placed[:, CENTRE].any()
    assert not placed[:, LFE].any()


@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("output_channels", [6, 8])
def test_all_speakers_is_as_loud_as_the_front_pair_alone(
    output_channels: int, source_channels: int
) -> None:
    """The speakers together carry the power of the source, and the front pair all of its bass."""
    source = _source(source_channels)
    front_pair = _place("front_speakers", source, output_channels)

    placed = _place("all_speakers", source, output_channels)

    assert _decibel(_power(placed, 1000, 4000) / _power(front_pair, 1000, 4000)) == pytest.approx(
        0.0, abs=0.01
    )
    assert _decibel(
        _power(placed[:, :2], 30, 120) / _power(front_pair[:, :2], 30, 120)
    ) == pytest.approx(0.0, abs=0.1)
    assert _power(placed[:, 2:], 30, 120) < _power(placed[:, :2], 30, 120) / 10000


@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("output_channels", [6, 8])
def test_the_upmix_keeps_the_bass_on_the_front_pair(
    output_channels: int, source_channels: int
) -> None:
    """Below the split each side plays on its front speaker at its own level, nowhere else."""
    placed = _place("upmix", _source(source_channels), output_channels)

    for side, (front, *_others) in _sides(output_channels, source_channels):
        assert _level(placed, front, BELOW[side]) == pytest.approx(LEVEL, rel=0.01), front
    for speaker in range(2, output_channels):
        for tone in BELOW:
            assert _level(placed, speaker, tone) < LEVEL / 100, (speaker, tone)
    assert not placed[:, LFE].any()


@pytest.mark.parametrize("output_channels", [6, 8])
def test_the_upmix_spreads_a_stereo_source_over_the_speakers(output_channels: int) -> None:
    """What both sides share reaches the centre, what they do not the surrounds, never the LFE."""
    time = np.arange(RATE) / RATE
    shared = LEVEL * np.sin(2 * np.pi * LEFT * time)
    opposite = LEVEL * np.sin(2 * np.pi * RIGHT * time)
    source = np.stack([shared + opposite, shared - opposite], axis=1)

    placed = _place("upmix", source, output_channels)

    tones = channel_tones(placed.astype("<f4").tobytes(), _pcm_format(output_channels))
    assert tones[CENTRE].get(LEFT, 0) > LEVEL / 4, tones
    assert tones[CENTRE].get(RIGHT, 0) < LEVEL / 20, tones
    surrounds = (*LEFT_SPEAKERS[output_channels][1:], *RIGHT_SPEAKERS[output_channels][1:])
    for channel in surrounds:
        assert tones[channel].get(RIGHT, 0) > LEVEL / 8, (channel, tones)
    assert not placed[:, LFE].any()


@pytest.mark.parametrize("output_channels", [6, 8])
def test_the_upmix_plays_a_mono_source_on_the_centre(output_channels: int) -> None:
    """A mono source is duplicated to stereo first, so all of it is shared by both sides."""
    placed = _place("upmix", _source(1), output_channels)

    assert _level(placed, CENTRE, ABOVE[0]) > LEVEL / 4
    assert not placed[:, LFE].any()


def _noise(rng: np.random.Generator) -> np.ndarray[Any, Any]:
    """Return two seconds of noise below and above the split, at one level."""
    spectrum = np.fft.rfft(rng.standard_normal(2 * RATE))
    frequencies = np.fft.rfftfreq(2 * RATE, 1 / RATE)
    bass, rest = spectrum.copy(), spectrum.copy()
    bass[(frequencies < 30) | (frequencies > 120)] = 0
    rest[(frequencies < 500) | (frequencies > 16000)] = 0
    parts = [np.fft.irfft(part, 2 * RATE) for part in (bass, rest)]
    return np.asarray(sum(0.05 * part / np.sqrt(np.mean(part**2)) for part in parts))


def _upmix_sources() -> dict[str, np.ndarray[Any, Any]]:
    """Return the kinds of sources the level of the upmix is measured on, by name."""
    rng = np.random.default_rng(7)

    def _mix(shared: float, opposite: float = 0.0) -> np.ndarray[Any, Any]:
        centre, left, right, wide = (_noise(rng) for _ in range(4))
        own = 1 - shared - opposite
        return np.stack(
            [
                shared**0.5 * centre + own**0.5 * left + opposite**0.5 * wide,
                shared**0.5 * centre + own**0.5 * right - opposite**0.5 * wide,
            ],
            axis=1,
        )

    return {
        "mono": _source(1),
        "both sides the same": np.repeat(_source(1), 2, axis=1),
        "one side only": _source(2, both=False),
        "tones apart": _source(2),
        "noise apart": _mix(0.0),
        "noise a quarter shared": _mix(0.25),
        "noise half shared": _mix(0.5),
        "noise three quarters shared": _mix(0.75),
        "noise half shared, a quarter in opposite phase": _mix(0.5, 0.25),
    }


@pytest.mark.parametrize("kind", list(_upmix_sources()))
@pytest.mark.parametrize("output_channels", [6, 8])
def test_the_upmix_is_about_as_loud_as_the_front_pair_alone(
    output_channels: int, kind: str
) -> None:
    """The speakers together stay within a dB of the source, and the bass is that of the source."""
    source = _upmix_sources()[kind]
    front_pair = _place("front_speakers", source, output_channels)

    placed = _place("upmix", source, output_channels)

    level = _decibel(_power(placed, 500, 16000) / _power(front_pair, 500, 16000))
    assert abs(level) < UPMIX_LEVEL_BAND, level
    assert _decibel(_power(placed, 30, 120) / _power(front_pair, 30, 120)) == pytest.approx(
        0.0, abs=0.2
    )


@pytest.mark.parametrize("output_channels", [6, 8])
def test_the_upmix_adds_its_make_up_to_the_part_above_the_split(output_channels: int) -> None:
    """A side that plays alone comes out of its front speaker with the make-up on top."""
    one_side = _source(2, both=False)

    placed = _place("upmix", one_side, output_channels)

    # the upmix itself leaves a side that plays alone 3 dB lower on its front speaker
    assert _level(placed, 0, ABOVE[0]) == pytest.approx(LEVEL * 2**-0.5 * MAKE_UP, rel=0.01)


@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
def test_the_two_parts_of_a_tone_at_the_split_add_up(
    stereo_sources: str, output_channels: int
) -> None:
    """Both parts of a source are lined up, so a tone at the split has the level of their sum."""
    above = _place(stereo_sources, _tones(ABOVE[0]).reshape(-1, 1), output_channels)
    front_above = _level(above, 0, ABOVE[0]) / LEVEL

    placed = _place(stereo_sources, _tones(SPLIT).reshape(-1, 1), output_channels)

    # half of the tone stays on the front pair, the other half plays as the part above the split
    assert _level(placed, 0, SPLIT) == pytest.approx(LEVEL * (0.5 + 0.5 * front_above), rel=0.02)


@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
@pytest.mark.parametrize("tone", [BELOW[0], LEFT, ABOVE[0]])
def test_a_steady_tone_at_full_scale_stays_within_full_scale(
    tone: int, stereo_sources: str, output_channels: int
) -> None:
    """A tone at full scale on both sides leaves no speaker above full scale while it lasts."""
    side = _tones(tone, seconds=1, level=1.0)

    placed = _place(stereo_sources, np.stack([side, side], axis=1), output_channels)

    # past its start, where the split has settled
    assert np.abs(placed[RATE // 4 :]).max() <= 1.0


@pytest.mark.parametrize("sample_rate", [44100, 48000, 88200, 96000, 192000])
@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
def test_the_placement_lines_up_with_its_source(
    stereo_sources: str, output_channels: int, sample_rate: int
) -> None:
    """Impulses in the first window and the last frame come out at their own sample."""
    # an odd length, one impulse well inside the first window of the upmix and one in the
    # last frame, which only a tail of the source itself carries
    length = sample_rate + 1234
    half = length // 2
    source = np.zeros((length, 2), dtype="<f4")
    source[1000] = 0.5
    source[length - 1] = 0.5

    placed = _place(stereo_sources, source, output_channels, sample_rate)

    assert len(placed) == length
    channels = [0, 1, CENTRE] if stereo_sources == "upmix" else [0, 1]
    for channel in channels:
        played = np.abs(placed[:, channel])
        assert played[:half].argmax() == 1000, channel
        assert played[half:].argmax() == length - 1 - half, channel
        assert played[length - 1] > 0.1, (channel, played[length - 1])


@pytest.mark.parametrize("sample_rate", [44100, 48000, 192000])
@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
def test_the_bass_lines_up_with_its_source(
    stereo_sources: str, output_channels: int, sample_rate: int
) -> None:
    """A pulse that holds bass only comes out of the front pair where the source has it."""
    # a pulse of 3 ms wide holds next to nothing above the split
    time = np.arange(sample_rate // 2) / sample_rate
    pulse = 0.5 * np.exp(-0.5 * ((time - 0.25) / 0.003) ** 2)
    source = np.stack([pulse, pulse], axis=1)

    placed = _place(stereo_sources, source, output_channels, sample_rate)

    assert len(placed) == len(source)
    for channel in (0, 1):
        # the low-pass of the split itself takes under 3 ms
        late = (int(np.abs(placed[:, channel]).argmax()) - int(pulse.argmax())) / sample_rate
        assert 0 <= late < 0.003, (channel, late)
        assert np.abs(placed[:, channel]).max() > 0.45, channel


@pytest.mark.parametrize("bit_depth", [16, 24])
@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
def test_integer_samples_are_placed_as_in_float(
    stereo_sources: str, output_channels: int, bit_depth: int
) -> None:
    """A part that passes full scale inside the placement is added up whole, as in float."""
    # the part above the split of a square wave at 0.55 reaches 1.1 where the wave turns,
    # and no speaker passes full scale
    full_scale = 2 ** (bit_depth - 1)
    wave = np.round(0.55 * full_scale * np.sign(_tones(50, level=1.0) + 1e-9)) / full_scale
    source = np.stack([wave, wave], axis=1)
    in_float = _place(stereo_sources, source, output_channels)
    assert np.abs(in_float).max() < 1.0

    placed = _place(stereo_sources, source, output_channels, bit_depth=bit_depth)

    assert len(placed) == len(in_float)
    np.testing.assert_allclose(placed, in_float, atol=1.5 / full_scale)


@pytest.mark.parametrize("bit_depth", [16, 24, 32])
@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("output_channels", [6, 8])
def test_front_speakers_only_plays_the_source_bit_for_bit(
    output_channels: int, source_channels: int, bit_depth: int
) -> None:
    """The default widens the source onto the front pair and changes none of its samples."""
    source = np.round(_source(source_channels) * 2**15) / 2**15
    layout = {6: "5.1", 8: "7.1"}[output_channels]
    widening = f"aresample=ochl={layout}:rematrix_maxval=1"
    if source_channels == 1:
        widening = f"pan=stereo|c0=c0|c1=c0,{widening}"
    args = get_ffmpeg_args(
        _pcm_format(source_channels, bit_depth=bit_depth),
        _pcm_format(output_channels, bit_depth=bit_depth),
        [],
    )
    assert args[args.index("-af") + 1] == widening
    assert "-filter_complex" not in args

    placed = _place("front_speakers", source, output_channels, bit_depth=bit_depth)

    np.testing.assert_array_equal(placed[:, 0], source[:, 0])
    np.testing.assert_array_equal(placed[:, 1], source[:, -1])
    assert not placed[:, 2:].any()


@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
@pytest.mark.parametrize("input_channels", [3, 4, 6, 8])
def test_a_source_of_more_than_two_channels_is_never_placed(
    stereo_sources: str, input_channels: int
) -> None:
    """A source with channels of its own plays as the core places it."""
    assert get_ffmpeg_stereo_source_filter(stereo_sources, input_channels, 6) is None
    assert get_ffmpeg_stereo_source_filter(stereo_sources, input_channels, 8) is None


@pytest.mark.parametrize("output_channels", [1, 2, 4])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
def test_a_stream_that_is_not_surround_gets_no_placement(
    stereo_sources: str, output_channels: int
) -> None:
    """Only a 5.1 or 7.1 stream has speakers to place a stereo source on."""
    assert get_ffmpeg_stereo_source_filter(stereo_sources, 2, output_channels) is None


@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize(
    ("stereo_sources", "output_channels", "placement"),
    [
        (
            "all_speakers",
            6,
            "pan=5.1|FL=0.7071067811865476*FL|FR=0.7071067811865476*FR"
            "|BL=0.7071067811865476*FL|BR=0.7071067811865476*FR",
        ),
        (
            "all_speakers",
            8,
            "pan=7.1|FL=0.5773502691896257*FL|FR=0.5773502691896257*FR"
            "|BL=0.5773502691896257*FL|BR=0.5773502691896257*FR"
            "|SL=0.5773502691896257*FL|SR=0.5773502691896257*FR",
        ),
        (
            "upmix",
            6,
            "apad=pad_len=2048,surround=chl_out=5.1:lfe=0,atrim=start_sample=2048,volume=2.0dB",
        ),
        (
            "upmix",
            8,
            "apad=pad_len=2048,surround=chl_out=7.1:lfe=0,atrim=start_sample=2048,volume=2.0dB",
        ),
    ],
)
def test_the_placement_in_a_5_1_or_7_1_stream_is_this_graph(
    stereo_sources: str, output_channels: int, placement: str, source_channels: int
) -> None:
    """The fragment of each placement, to the character."""
    layout = {6: "5.1", 8: "7.1"}[output_channels]
    both_sides = "pan=stereo|c0=c0|c1=c0," if source_channels == 1 else ""

    fragment = get_ffmpeg_stereo_source_filter(stereo_sources, source_channels, output_channels)

    assert fragment == ComplexFilter(
        body=f"[{{in}}]aformat=sample_fmts=fltp,{both_sides}asplit=2[{{out}}low][{{out}}high];"
        f"[{{out}}low]lowpass=f=250:p=2,lowpass=f=250:p=2,pan={layout}|FL=FL|FR=FR[{{out}}front];"
        f"[{{out}}high]highpass=f=250:p=2,highpass=f=250:p=2,{placement}[{{out}}placed];"
        "[{out}front][{out}placed]amix=inputs=2:normalize=0:duration=first[{out}]"
    )


@pytest.mark.parametrize("stereo_sources", ["front_speakers", "unknown"])
def test_front_speakers_only_adds_nothing(stereo_sources: str) -> None:
    """The default, and a value the server does not know, leave the widening onto the front pair."""
    assert get_ffmpeg_stereo_source_filter(stereo_sources, 2, 6) is None
    assert get_ffmpeg_stereo_source_filter(stereo_sources, 1, 8) is None


def _music(sample_rate: int, seconds: int = 3) -> np.ndarray[Any, Any]:
    """Return stereo audio of bass that plays on and of noise the sides share in part."""
    time = np.arange(seconds * sample_rate) / sample_rate
    noise = np.random.default_rng(7).uniform(-0.1, 0.1, (3, len(time)))
    return np.stack(
        [
            0.3 * np.sin(2 * np.pi * 110 * time + side) + noise[0] + noise[1 + side]
            for side in (0, 1)
        ],
        axis=1,
    )


@pytest.mark.parametrize("frames_ahead", [0, 1, 4095, 4096, 4097, 6143, 6144, 480000, 1234567])
def test_the_lead_in_starts_on_a_window_of_the_upmix(frames_ahead: int) -> None:
    """A read starts a window of the upmix ahead, where a window from the first frame starts."""
    lead_in = get_stereo_source_lead_in(frames_ahead)

    if frames_ahead < 6144:
        # all there is, which starts on the first frame
        assert lead_in == frames_ahead
    else:
        assert 4096 <= lead_in < 6144
        assert (frames_ahead - lead_in) % 2048 == 0


@pytest.mark.parametrize("sample_rate", [44100, 48000, 96000, 192000])
@pytest.mark.parametrize("position", [1234, 6789, 100000])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
def test_a_placement_that_starts_on_its_lead_in_goes_on_as_one_that_never_stopped(
    stereo_sources: str, position: int, sample_rate: int
) -> None:
    """A read inside a source places it as the read from its start does, to within -80 dBFS."""
    source = _music(sample_rate)
    whole = _place(stereo_sources, source, 6, sample_rate)
    lead_in = get_stereo_source_lead_in(position)

    placed = _place(stereo_sources, source[position - lead_in :], 6, sample_rate, lead_in=lead_in)

    assert len(placed) == len(source) - position
    np.testing.assert_allclose(placed, whole[position:], atol=1e-4)
    # which a placement that starts at the read does not: it clicks
    cold = _place(stereo_sources, source[position:], 6, sample_rate)
    assert np.abs(cold - whole[position:]).max() > 0.05


@pytest.mark.parametrize("frames", [0, 1, 319, 2047, 2049])
@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", PLACEMENTS)
def test_a_short_or_an_empty_source_keeps_its_length(
    stereo_sources: str, output_channels: int, frames: int
) -> None:
    """A source shorter than a window of the upmix, or without audio, comes out as long as it is."""
    source = _music(RATE, 1)[:frames]

    placed = _place(stereo_sources, source, output_channels)

    assert len(placed) == frames
    if frames:
        # its first and its last frame are there
        assert placed[0, :2].any()
        assert placed[-1, :2].any()


@pytest.mark.parametrize("gain", [-6.3, 6.3])
@pytest.mark.parametrize("bit_depth", [16, 24, 32])
def test_the_first_frames_of_a_stream_get_a_gain_of_their_own(bit_depth: int, gain: float) -> None:
    """The gain holds up to the frame it ends on, and integer samples are not rounded or cut."""
    frames = 5000
    source = _to_frames(_to_pcm(_music(RATE, 1), bit_depth), 2, bit_depth)
    filters = get_lead_in_gain_filters(frames, gain)
    args = get_ffmpeg_args(_pcm_format(2, RATE, bit_depth), _pcm_format(2), filters)

    gained = _to_frames(
        subprocess.run(  # noqa: S603
            args, input=_to_pcm(source, bit_depth), check=True, capture_output=True
        ).stdout,
        2,
    )

    if gain > 0:
        # the raise takes samples past full scale
        assert np.abs(source[:frames]).max() * 10 ** (gain / 20) > 1
    np.testing.assert_allclose(gained[:frames], source[:frames] * 10 ** (gain / 20), atol=1e-6)
    np.testing.assert_allclose(gained[frames:], source[frames:], atol=1e-6)
