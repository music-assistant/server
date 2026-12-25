"""Tests for the placement of a mono or stereo source in a 5.1 or 7.1 stream, through FFmpeg."""

from __future__ import annotations

import subprocess

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.helpers.ffmpeg import get_ffmpeg_args, get_ffmpeg_stereo_source_filter
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    RATE,
    TONES,
    assert_tones,
    channel_tones,
    tone_pcm,
)

LEFT, RIGHT = TONES[0], TONES[1]
# the speakers of each side of a layout, by channel index in FLAC order
LEFT_SPEAKERS = {6: (0, 4), 8: (0, 4, 6)}
RIGHT_SPEAKERS = {6: (1, 5), 8: (1, 5, 7)}
CENTRE, LFE = 2, 3


def _pcm_format(channels: int, sample_rate: int = RATE) -> AudioFormat:
    """Return float PCM of a channel count."""
    return AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=sample_rate,
        bit_depth=32,
        channels=channels,
    )


def _place(
    stereo_sources: str,
    pcm: bytes,
    input_channels: int,
    output_channels: int,
    sample_rate: int = RATE,
) -> bytes:
    """
    Run audio through FFmpeg with the arguments a read of an item builds, and return the result.

    :param stereo_sources: The stereo sources choice.
    :param pcm: Float PCM of the source.
    :param input_channels: Channel count of the source.
    :param output_channels: Channel count of the stream.
    :param sample_rate: Sample rate of the source and of the stream.
    """
    placement = get_ffmpeg_stereo_source_filter(stereo_sources, input_channels, output_channels)
    assert placement is not None
    args = get_ffmpeg_args(
        _pcm_format(input_channels, sample_rate),
        _pcm_format(output_channels, sample_rate),
        [placement],
        channel_conform=False,
    )
    return subprocess.run(args, input=pcm, check=True, capture_output=True).stdout  # noqa: S603


def _frames(pcm: bytes, channels: int) -> np.ndarray:
    """Return float PCM as an array of frames."""
    return np.frombuffer(pcm, "<f4").reshape(-1, channels)


@pytest.mark.parametrize("output_channels", [6, 8])
def test_all_speakers_plays_each_side_on_every_speaker_of_that_side(output_channels: int) -> None:
    """Left plays on every left speaker and right on every right one, at their own level."""
    pcm = _place("all_speakers", tone_pcm(2), 2, output_channels)

    expected: list[dict[int, float]] = [{} for _ in range(output_channels)]
    for channel in LEFT_SPEAKERS[output_channels]:
        expected[channel] = {LEFT: LEVEL}
    for channel in RIGHT_SPEAKERS[output_channels]:
        expected[channel] = {RIGHT: LEVEL}
    assert_tones(pcm, _pcm_format(output_channels), expected)
    frames = _frames(pcm, output_channels)
    # centre and LFE are silent, not just free of the tones
    assert not frames[:, CENTRE].any()
    assert not frames[:, LFE].any()


@pytest.mark.parametrize("output_channels", [6, 8])
def test_all_speakers_plays_a_mono_source_on_every_speaker(output_channels: int) -> None:
    """A mono source plays as stereo with the same audio on both sides."""
    pcm = _place("all_speakers", tone_pcm(1), 1, output_channels)

    expected: list[dict[int, float]] = [{LEFT: LEVEL} for _ in range(output_channels)]
    expected[CENTRE] = expected[LFE] = {}
    assert_tones(pcm, _pcm_format(output_channels), expected)


@pytest.mark.parametrize("output_channels", [6, 8])
def test_the_upmix_spreads_a_stereo_source_over_the_speakers(output_channels: int) -> None:
    """What both sides share reaches the centre, what they do not the surrounds, never the LFE."""
    time = np.arange(RATE) / RATE
    shared = LEVEL * np.sin(2 * np.pi * LEFT * time)
    opposite = LEVEL * np.sin(2 * np.pi * RIGHT * time)
    pcm = np.stack([shared + opposite, shared - opposite], axis=1).astype("<f4").tobytes()

    placed = _place("upmix", pcm, 2, output_channels)

    tones = channel_tones(placed, _pcm_format(output_channels))
    assert tones[CENTRE].get(LEFT, 0) > LEVEL / 4, tones
    assert tones[CENTRE].get(RIGHT, 0) < LEVEL / 20, tones
    surrounds = (*LEFT_SPEAKERS[output_channels][1:], *RIGHT_SPEAKERS[output_channels][1:])
    for channel in surrounds:
        assert tones[channel].get(RIGHT, 0) > LEVEL / 8, (channel, tones)
    assert not _frames(placed, output_channels)[:, LFE].any()


@pytest.mark.parametrize("output_channels", [6, 8])
def test_the_upmix_plays_a_mono_source_on_the_centre(output_channels: int) -> None:
    """A mono source is duplicated to stereo first, so all of it is shared by both sides."""
    tones = channel_tones(
        _place("upmix", tone_pcm(1), 1, output_channels), _pcm_format(output_channels)
    )

    assert tones[CENTRE].get(LEFT, 0) > LEVEL / 4, tones
    assert not tones[LFE]


@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
def test_a_full_scale_source_stays_within_full_scale(
    stereo_sources: str, output_channels: int
) -> None:
    """A source at full scale on both sides leaves no speaker above full scale."""
    side = np.sin(2 * np.pi * LEFT * np.arange(RATE) / RATE)
    pcm = np.stack([side, side], axis=1).astype("<f4").tobytes()

    placed = _frames(_place(stereo_sources, pcm, 2, output_channels), output_channels)

    assert np.abs(placed).max() <= 1.0


@pytest.mark.parametrize("sample_rate", [44100, 48000, 88200, 96000, 192000])
@pytest.mark.parametrize("output_channels", [6, 8])
@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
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

    placed = _frames(
        _place(stereo_sources, source.tobytes(), 2, output_channels, sample_rate),
        output_channels,
    )

    assert len(placed) == length
    channels = [0, 1, CENTRE] if stereo_sources == "upmix" else [0, 1]
    for channel in channels:
        played = np.abs(placed[:, channel])
        assert played[:half].argmax() == 1000, channel
        assert played[half:].argmax() == length - 1 - half, channel
        assert played[length - 1] > 0.1, (channel, played[length - 1])


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
@pytest.mark.parametrize("input_channels", [3, 4, 6, 8])
def test_a_source_of_more_than_two_channels_is_never_placed(
    stereo_sources: str, input_channels: int
) -> None:
    """A source with channels of its own plays as the core places it."""
    assert get_ffmpeg_stereo_source_filter(stereo_sources, input_channels, 6) is None
    assert get_ffmpeg_stereo_source_filter(stereo_sources, input_channels, 8) is None


@pytest.mark.parametrize("output_channels", [1, 2, 4])
@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
def test_a_stream_that_is_not_surround_gets_no_placement(
    stereo_sources: str, output_channels: int
) -> None:
    """Only a 5.1 or 7.1 stream has speakers to place a stereo source on."""
    assert get_ffmpeg_stereo_source_filter(stereo_sources, 2, output_channels) is None


@pytest.mark.parametrize("stereo_sources", ["front_speakers", "unknown"])
def test_front_speakers_only_adds_nothing(stereo_sources: str) -> None:
    """The default, and a value the server does not know, leave the widening onto the front pair."""
    assert get_ffmpeg_stereo_source_filter(stereo_sources, 2, 6) is None
    assert get_ffmpeg_stereo_source_filter(stereo_sources, 1, 8) is None
