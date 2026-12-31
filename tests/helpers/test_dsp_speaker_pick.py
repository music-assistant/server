"""Tests for the pick of the channels of one speaker out of a 5.1 or 7.1 stream."""

from __future__ import annotations

import subprocess

import numpy as np
import pytest
from music_assistant_models.enums import SpeakerChannel

from music_assistant.helpers.dsp import speaker_pick_filter
from music_assistant.helpers.ffmpeg import get_ffmpeg_args
from tests.controllers.streams.multi_channel_rig import tone_pcm
from tests.helpers.test_stereo_source_filter import _pcm_format, _to_frames

C = SpeakerChannel


@pytest.mark.parametrize(
    ("speaker_channels", "stream_channels", "wire_channels", "pick", "picked"),
    [
        pytest.param([C.FRONT_CENTER], 6, None, "pan=mono|c0=FC", [2], id="one channel"),
        pytest.param([C.LFE], 6, 1, "pan=mono|c0=LFE", [3], id="the subwoofer in mono"),
        pytest.param(
            [C.LFE], 8, 2, "pan=stereo|c0=LFE|c1=LFE", [3, 3], id="the subwoofer in stereo"
        ),
        pytest.param(
            [C.LFE], 6, 3, "pan=3c|c0=LFE|c1=LFE|c2=LFE", [3, 3, 3], id="in three channels"
        ),
        pytest.param(
            [C.FRONT_LEFT, C.FRONT_RIGHT], 6, None, "pan=stereo|c0=FL|c1=FR", [0, 1], id="a pair"
        ),
        pytest.param(
            [C.FRONT_RIGHT, C.FRONT_LEFT], 8, 2, "pan=stereo|c0=FR|c1=FL", [1, 0], id="its order"
        ),
        # the surround pair of a 5.1 stream is the BL/BR of FFmpeg's layout
        pytest.param(
            [C.SIDE_LEFT, C.SIDE_RIGHT], 6, None, "pan=stereo|c0=BL|c1=BR", [4, 5], id="5.1 sides"
        ),
        pytest.param(
            [C.SIDE_LEFT, C.SIDE_RIGHT], 8, None, "pan=stereo|c0=SL|c1=SR", [6, 7], id="7.1 sides"
        ),
        pytest.param([C.BACK_RIGHT], 8, 2, "pan=stereo|c0=BR|c1=BR", [5, 5], id="a rear speaker"),
        pytest.param(
            [C.FRONT_LEFT, C.FRONT_RIGHT, C.FRONT_CENTER],
            6,
            None,
            "pan=3c|c0=FL|c1=FR|c2=FC",
            [0, 1, 2],
            id="three channels",
        ),
    ],
)
def test_a_speaker_gets_its_channels_of_the_stream_and_nothing_else(
    speaker_channels: list[SpeakerChannel],
    stream_channels: int,
    wire_channels: int | None,
    pick: str,
    picked: list[int],
) -> None:
    """Each channel the speaker is sent holds one channel of the stream, sample for sample."""
    assert speaker_pick_filter(speaker_channels, stream_channels, wire_channels) == pick
    source = tone_pcm(stream_channels)
    args = get_ffmpeg_args(
        _pcm_format(stream_channels), _pcm_format(len(picked)), [pick], channel_conform=False
    )

    output = subprocess.run(args, input=source, check=True, capture_output=True).stdout  # noqa: S603

    np.testing.assert_array_equal(
        _to_frames(output, len(picked)), _to_frames(source, stream_channels)[:, picked]
    )


@pytest.mark.parametrize(
    ("speaker_channels", "stream_channels", "wire_channels", "message"),
    [
        pytest.param([C.BACK_LEFT], 6, None, "does not hold", id="no rear pair in 5.1"),
        pytest.param([C.FRONT_LEFT], 2, None, "does not hold", id="a stereo stream"),
        pytest.param([C.TOP_CENTER], 8, None, "does not hold", id="a channel of no stream"),
        pytest.param([], 6, None, "does not hold", id="no channel"),
        pytest.param([C.FRONT_LEFT, C.FRONT_RIGHT], 6, 1, "do not fill 1", id="a pair in mono"),
        pytest.param([C.FRONT_LEFT, C.FRONT_RIGHT], 6, 3, "do not fill 3", id="a pair in three"),
    ],
)
def test_a_pick_the_stream_can_not_give_is_refused(
    speaker_channels: list[SpeakerChannel],
    stream_channels: int,
    wire_channels: int | None,
    message: str,
) -> None:
    """A channel the stream does not hold, or a count the channels do not fill, is an error."""
    with pytest.raises(ValueError, match=message):
        speaker_pick_filter(speaker_channels, stream_channels, wire_channels)
