"""Tests for bringing audio into the layout of a multi-channel player, through FFmpeg."""

from __future__ import annotations

import subprocess
from typing import Any

import numpy as np
import pytest
from music_assistant_models.enums import ChannelLayout

from music_assistant.helpers.dsp import ComplexFilter
from music_assistant.helpers.ffmpeg import (
    get_ffmpeg_args,
    get_ffmpeg_layout_filter,
    get_ffmpeg_stereo_source_filter,
    get_fold_scale,
    get_layout_stream_channels,
)
from tests.controllers.streams.multi_channel_rig import LEVEL, RATE, TONES
from tests.helpers.test_stereo_source_filter import (
    ABOVE,
    _decibel,
    _level,
    _pcm_format,
    _power,
    _source,
    _to_frames,
    _upmix_sources,
)

L = ChannelLayout
# the channels of a 5.1 and a 7.1 stream, as FFmpeg names them. The surround pair of 5.1
# audio, and of a layout that plays in a 5.1 stream, is the BL/BR of that stream
NAMES = {
    6: ["FL", "FR", "FC", "LFE", "BL", "BR"],
    8: ["FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"],
}
WIDE_LAYOUTS = [L.LAYOUT_3_0, L.LAYOUT_3_1, L.LAYOUT_4_0, L.LAYOUT_4_1, L.LAYOUT_5_0]
WIDE_LAYOUTS += [L.LAYOUT_5_1, L.LAYOUT_7_1]
STEREO_STREAM_LAYOUTS = [L.STEREO, L.LAYOUT_1_1, L.LAYOUT_2_1, L.UNKNOWN]
# The level at which each channel of a 5.1 or a 7.1 item plays on a channel of the stream of a
# layout: the left side, the centre and the LFE. The right side mirrors the left one. A
# channel of the stream that is not named gets nothing.
_3_0 = {"FL": {"FL": 0.586, "BL": 0.414}, "FC": {"FC": 0.586}}
_4_0 = {"FL": {"FL": 0.586, "FC": 0.414}, "BL": {"BL": 0.586}}
_5_0 = {"FL": {"FL": 1.0}, "FC": {"FC": 1.0}, "BL": {"BL": 1.0}}
_3_0_OF_7_1 = {"FL": {"FL": 0.414, "BL": 0.293, "SL": 0.293}, "FC": {"FC": 0.414}}
_4_0_OF_7_1 = {"FL": {"FL": 0.586, "FC": 0.414}, "BL": {"BL": 0.414, "SL": 0.586}}
_5_0_OF_7_1 = {"FL": {"FL": 0.586}, "FC": {"FC": 0.586}, "BL": {"BL": 0.414, "SL": 0.586}}
FOLDS: dict[tuple[ChannelLayout, int], dict[str, dict[str, float]]] = {
    (L.LAYOUT_3_0, 6): _3_0,
    (L.LAYOUT_3_1, 6): {**_3_0, "LFE": {"LFE": 0.586}},
    (L.LAYOUT_4_0, 6): _4_0,
    (L.LAYOUT_4_1, 6): {**_4_0, "LFE": {"LFE": 0.586}},
    (L.LAYOUT_5_0, 6): _5_0,
    (L.LAYOUT_5_1, 6): {**_5_0, "LFE": {"LFE": 1.0}},
    # the surround pair of the item plays on the side pair, the rear pair stays silent
    (L.LAYOUT_7_1, 6): {"FL": {"FL": 1.0}, "FC": {"FC": 1.0}, "LFE": {"LFE": 1.0}, "SL": {"BL": 1}},
    (L.LAYOUT_3_0, 8): _3_0_OF_7_1,
    (L.LAYOUT_3_1, 8): {**_3_0_OF_7_1, "LFE": {"LFE": 0.414}},
    (L.LAYOUT_4_0, 8): _4_0_OF_7_1,
    (L.LAYOUT_4_1, 8): {**_4_0_OF_7_1, "LFE": {"LFE": 0.586}},
    (L.LAYOUT_5_0, 8): _5_0_OF_7_1,
    (L.LAYOUT_5_1, 8): {**_5_0_OF_7_1, "LFE": {"LFE": 0.586}},
    (L.LAYOUT_7_1, 8): {name: {name: 1.0} for name in ("FL", "FC", "LFE", "BL", "SL")},
}
# the channels of the stream of each layout that no speaker of it plays
NO_SPEAKER = {
    L.LAYOUT_3_0: ["LFE", "BL", "BR"],
    L.LAYOUT_3_1: ["BL", "BR"],
    L.LAYOUT_4_0: ["FC", "LFE"],
    L.LAYOUT_4_1: ["FC"],
    L.LAYOUT_5_0: ["LFE"],
    L.LAYOUT_5_1: [],
    L.LAYOUT_7_1: [],
}
# how far the level of the upmix in the room lies from that of its source, in dB. A layout
# without surround speakers has no speaker for what the two sides of a source do not share
UPMIX_LEVEL_BAND = {L.LAYOUT_3_0: 1.9, L.LAYOUT_3_1: 1.9, L.LAYOUT_4_0: 0.35, L.LAYOUT_4_1: 0.35}


def _right(name: str) -> str:
    """Return the channel on the right side that mirrors one on the left side."""
    return f"{name[0]}R" if name in ("FL", "BL", "SL") else name


def _into_layout(
    layout: ChannelLayout, frames: np.ndarray[Any, Any], stereo_sources: str = "front_speakers"
) -> np.ndarray[Any, Any]:
    """
    Run float audio through FFmpeg into the stream of a layout and return the result.

    :param layout: The layout of the multi-channel player.
    :param frames: The audio, one column per channel.
    :param stereo_sources: The stereo sources choice.
    """
    channels = get_layout_stream_channels(layout)
    assert channels is not None
    layout_filter = get_ffmpeg_layout_filter(layout, frames.shape[1], stereo_sources)
    args = get_ffmpeg_args(
        _pcm_format(frames.shape[1]),
        _pcm_format(channels),
        [layout_filter] if layout_filter else [],
        channel_conform=False,
    )
    placed = subprocess.run(  # noqa: S603
        args, input=frames.astype("<f4").tobytes(), check=True, capture_output=True
    ).stdout
    return _to_frames(placed, channels)


def _item(channels: int, level: float = LEVEL, same_tone: bool = False) -> np.ndarray[Any, Any]:
    """
    Return two seconds of audio with a tone on each channel.

    :param channels: The channel count of the audio.
    :param level: The level of each tone.
    :param same_tone: True to give every channel the same tone, in phase.
    """
    time = np.arange(2 * RATE) / RATE
    tones = [TONES[0] if same_tone else TONES[channel] for channel in range(channels)]
    return np.stack([level * np.sin(2 * np.pi * tone * time) for tone in tones], axis=1)


@pytest.mark.parametrize(("layout", "item_channels"), list(FOLDS))
def test_an_item_of_5_1_or_7_1_plays_on_the_speakers_of_the_layout(
    layout: ChannelLayout, item_channels: int
) -> None:
    """
    Each channel of the item plays at its level on the speakers of the layout, and nowhere else.

    A channel the layout has no speaker for is folded into the speakers next to it, and a
    channel of the stream without a speaker is silent to the sample.
    """
    stream = NAMES[get_layout_stream_channels(layout) or 0]
    expected: dict[str, dict[str, float]] = {name: {} for name in stream}
    for name, sources in FOLDS[layout, item_channels].items():
        expected[name] = sources
        expected[_right(name)] = {_right(source): gain for source, gain in sources.items()}

    placed = _into_layout(layout, _item(item_channels))

    assert placed.shape == (2 * RATE, len(stream))
    for index, name in enumerate(stream):
        found = {
            source: round(_level(placed, index, TONES[channel]) / LEVEL, 3)
            for channel, source in enumerate(NAMES[item_channels])
        }
        assert {source: gain for source, gain in found.items() if gain > 0.001} == pytest.approx(
            expected[name], abs=0.001
        ), name
        if name in NO_SPEAKER[layout]:
            assert not placed[:, index].any(), name


@pytest.mark.parametrize(("layout", "item_channels"), list(FOLDS))
def test_an_item_at_full_scale_stays_within_full_scale(
    layout: ChannelLayout, item_channels: int
) -> None:
    """Channels that are folded together at full scale reach full scale and do not pass it."""
    placed = _into_layout(layout, _item(item_channels, level=1.0, same_tone=True))

    assert np.abs(placed).max() == pytest.approx(1.0, abs=1e-4)
    assert np.abs(placed).max() <= 1.0 + 1e-6


@pytest.mark.parametrize(
    ("layout", "item_channels", "layout_filter"),
    [
        (L.LAYOUT_5_1, 6, None),
        (L.LAYOUT_7_1, 8, None),
        (L.LAYOUT_5_1, 8, "aresample=ochl=5.1(side):rematrix_maxval=1,aresample=ochl=5.1"),
        (L.LAYOUT_7_1, 6, "aresample=ochl=5.1(side):rematrix_maxval=1,aresample=ochl=7.1"),
        (L.LAYOUT_3_1, 6, "aresample=ochl=3.1:rematrix_maxval=1,aresample=ochl=5.1"),
        (L.LAYOUT_4_0, 8, "aresample=ochl=quad(side):rematrix_maxval=1,aresample=ochl=5.1"),
        (L.LAYOUT_4_1, 6, "aresample=ochl=FL+FR+LFE+SL+SR:rematrix_maxval=1,aresample=ochl=5.1"),
        (L.LAYOUT_5_0, 6, "aresample=ochl=5.0(side):rematrix_maxval=1,aresample=ochl=5.1"),
    ],
)
def test_the_filter_of_an_item_of_5_1_or_7_1(
    layout: ChannelLayout, item_channels: int, layout_filter: str | None
) -> None:
    """An item in the layout of the player gets no filter, any other one is folded by name."""
    if layout_filter is not None:
        layout_filter += ":rematrix_maxval=1"
    assert get_ffmpeg_layout_filter(layout, item_channels) == layout_filter


@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("layout", WIDE_LAYOUTS)
def test_a_stereo_item_plays_on_the_front_pair_bit_for_bit(
    layout: ChannelLayout, source_channels: int
) -> None:
    """By default the front pair plays a mono or stereo item as it is, every other speaker nothing."""
    source = _source(source_channels).astype("<f4")

    placed = _into_layout(layout, source)

    np.testing.assert_array_equal(placed[:, 0], source[:, 0])
    np.testing.assert_array_equal(placed[:, 1], source[:, -1])
    assert not placed[:, 2:].any()


@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("layout", [L.LAYOUT_3_0, L.LAYOUT_3_1])
def test_all_speakers_of_a_layout_with_one_speaker_a_side_is_the_front_pair(
    layout: ChannelLayout, source_channels: int
) -> None:
    """A layout whose only speakers of a side are the front ones has nothing to share with."""
    in_front = get_ffmpeg_layout_filter(layout, source_channels)

    assert isinstance(in_front, str)
    assert get_ffmpeg_layout_filter(layout, source_channels, "all_speakers") == in_front


@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize(
    ("layout", "stereo_sources"),
    [
        (L.LAYOUT_4_0, "all_speakers"),
        (L.LAYOUT_4_1, "all_speakers"),
        (L.LAYOUT_5_0, "all_speakers"),
        (L.LAYOUT_5_1, "all_speakers"),
        (L.LAYOUT_7_1, "all_speakers"),
        (L.LAYOUT_5_0, "upmix"),
        (L.LAYOUT_5_1, "upmix"),
        (L.LAYOUT_7_1, "upmix"),
    ],
)
def test_a_stereo_item_is_placed_as_on_a_player_that_takes_the_stream(
    layout: ChannelLayout, stereo_sources: str, source_channels: int
) -> None:
    """Where the placement of a 5.1 or 7.1 player fits the speakers of the layout, it is that one."""
    channels = get_layout_stream_channels(layout)
    assert channels is not None
    placement = get_ffmpeg_stereo_source_filter(stereo_sources, source_channels, channels)

    assert isinstance(placement, ComplexFilter)
    assert get_ffmpeg_layout_filter(layout, source_channels, stereo_sources) == placement


@pytest.mark.parametrize(
    ("layout", "upmix"),
    [
        (L.LAYOUT_3_0, "surround=chl_out=3.0:lfe=0"),
        (L.LAYOUT_3_1, "surround=chl_out=3.0:lfe=0"),
        (L.LAYOUT_4_0, "surround=chl_out=quad:lfe=0"),
        (L.LAYOUT_4_1, "surround=chl_out=quad:lfe=0"),
    ],
)
def test_the_upmix_into_a_layout_of_three_or_four_main_speakers(
    layout: ChannelLayout, upmix: str
) -> None:
    """The upmix makes the speakers the layout has, 3 dB up, on the bass of the front pair."""
    assert get_ffmpeg_layout_filter(layout, 2, "upmix") == ComplexFilter(
        body="[{in}]aformat=sample_fmts=fltp,asplit=2[{out}low][{out}high];"
        "[{out}low]lowpass=f=250:p=2,lowpass=f=250:p=2,pan=5.1|FL=FL|FR=FR[{out}front];"
        f"[{{out}}high]highpass=f=250:p=2,highpass=f=250:p=2,apad=pad_len=2048,{upmix},"
        "atrim=start_sample=2048,aresample=ochl=5.1:rematrix_maxval=1,volume=3.0dB[{out}placed];"
        "[{out}front][{out}placed]amix=inputs=2:normalize=0:duration=first[{out}]"
    )


@pytest.mark.parametrize("kind", list(_upmix_sources()))
@pytest.mark.parametrize("layout", list(UPMIX_LEVEL_BAND))
def test_the_upmix_plays_on_the_speakers_of_the_layout_at_the_level_of_its_source(
    layout: ChannelLayout, kind: str
) -> None:
    """The speakers together stay near the level of the source, a channel without one is silent."""
    source = _upmix_sources()[kind]
    front_pair = _into_layout(layout, source)

    placed = _into_layout(layout, source, "upmix")

    assert placed.shape == front_pair.shape
    level = _decibel(_power(placed, 500, 16000) / _power(front_pair, 500, 16000))
    assert abs(level) < UPMIX_LEVEL_BAND[layout], level
    assert _decibel(_power(placed, 30, 120) / _power(front_pair, 30, 120)) == pytest.approx(
        0.0, abs=0.2
    )
    silent = {*NO_SPEAKER[layout], "LFE"}
    for index, name in enumerate(NAMES[6]):
        if name in silent:
            assert not placed[:, index].any(), name
        elif kind.startswith("noise"):
            # two sides that differ reach every speaker the layout has
            assert placed[:, index].any(), name


@pytest.mark.parametrize("layout", list(UPMIX_LEVEL_BAND))
def test_the_upmix_into_a_layout_lines_up_with_its_source(layout: ChannelLayout) -> None:
    """Impulses in the first window and the last frame come out at their own sample."""
    length = RATE + 1234
    half = length // 2
    source = np.zeros((length, 2), dtype="<f4")
    source[1000] = 0.5
    source[length - 1] = 0.5

    placed = _into_layout(layout, source, "upmix")

    assert len(placed) == length
    for channel in (0, 1):
        played = np.abs(placed[:, channel])
        assert played[:half].argmax() == 1000, channel
        assert played[half:].argmax() == length - 1 - half, channel


@pytest.mark.parametrize("layout", [L.LAYOUT_4_0, L.LAYOUT_4_1])
def test_all_speakers_of_a_layout_without_a_centre_shares_a_side_over_its_two_speakers(
    layout: ChannelLayout,
) -> None:
    """Above the bass each speaker of a side plays 3 dB under the source, the centre nothing."""
    placed = _into_layout(layout, _source(2), "all_speakers")

    for side, speakers in enumerate(((0, 4), (1, 5))):
        for speaker in speakers:
            assert _level(placed, speaker, ABOVE[side]) == pytest.approx(
                LEVEL * 2**-0.5, rel=0.01
            ), speaker
    assert not placed[:, 2:4].any()


@pytest.mark.parametrize("layout", STEREO_STREAM_LAYOUTS)
def test_a_layout_that_plays_in_a_stereo_stream_has_no_filter(layout: ChannelLayout) -> None:
    """A stereo pair and a set with a subwoofer alone play a stereo stream, as it is."""
    assert get_layout_stream_channels(layout) is None
    with pytest.raises(ValueError, match="plays in a stereo stream"):
        get_ffmpeg_layout_filter(layout, 2)


def test_the_stream_of_a_layout() -> None:
    """Only a layout with rear speakers next to its surround pair plays in a 7.1 stream."""
    assert {layout: get_layout_stream_channels(layout) for layout in WIDE_LAYOUTS} == {
        L.LAYOUT_3_0: 6,
        L.LAYOUT_3_1: 6,
        L.LAYOUT_4_0: 6,
        L.LAYOUT_4_1: 6,
        L.LAYOUT_5_0: 6,
        L.LAYOUT_5_1: 6,
        L.LAYOUT_7_1: 8,
    }


@pytest.mark.parametrize("stream_channels", [2, 6, 8])
@pytest.mark.parametrize("item_layout", ["3.0", "quad", "5.0", "5.1", "7.1"])
def test_the_scale_of_a_fold_is_that_of_ffmpeg(item_layout: str, stream_channels: int) -> None:
    """The front channels of an item keep the level that is named for its fold."""
    channels = {"3.0": 3, "quad": 4, "5.0": 5, "5.1": 6, "7.1": 8}[item_layout]
    frames = np.zeros((RATE // 10, channels), dtype="<f4")
    frames[:, :2] = LEVEL
    args = get_ffmpeg_args(_pcm_format(channels), _pcm_format(stream_channels), [])
    # PCM does not name its channels, and FFmpeg guesses another layout for some counts
    args[args.index("-i") : args.index("-i")] = ["-channel_layout", item_layout]
    output = subprocess.run(args, input=frames.tobytes(), capture_output=True, check=True).stdout  # noqa: S603

    folded = np.frombuffer(output, "<f4").reshape(-1, stream_channels)

    scale = get_fold_scale(channels, stream_channels)
    assert folded[len(folded) // 2, :2] == pytest.approx([LEVEL * scale] * 2, rel=1e-4)


@pytest.mark.parametrize(("layout", "item_channels"), list(FOLDS))
def test_the_scale_of_a_fold_into_a_layout_is_that_of_ffmpeg(
    layout: ChannelLayout, item_channels: int
) -> None:
    """The front channels of an item keep the level that is named for a multi-channel player."""
    frames = np.zeros((RATE // 10, item_channels), dtype="<f4")
    frames[:, :2] = LEVEL
    stream_channels = get_layout_stream_channels(layout)
    assert stream_channels is not None

    folded = _into_layout(layout, frames)

    scale = get_fold_scale(item_channels, stream_channels, layout)
    assert folded[len(folded) // 2, :2] == pytest.approx([LEVEL * scale] * 2, rel=1e-4)
