"""
DSP filters on a single speaker of a 5.1 or 7.1 stream.

The tone tests play one tone per channel through FFmpeg and check each channel of the
output: the speaker a filter is set on changes, every other speaker passes bit for bit.
"""

from __future__ import annotations

import subprocess
import wave
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.dsp import (
    AudioChannel,
    ConvolutionFilter,
    DSPConfig,
    DSPFilter,
    HighLowPassFilter,
    HighLowPassMode,
    HighLowPassSlope,
    ParametricEQBand,
    ParametricEQBandType,
    ParametricEQFilter,
    SafetyLimiterFilter,
    SpeakerDistanceFilter,
)
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.dsp import (
    SPEED_OF_SOUND_M_S,
    STREAM_SPEAKERS,
    ComplexFilter,
    ComplexFilterInput,
    convolution_ir_ids,
    filter_to_ffmpeg_params,
    joined_chains_filter,
    speaker_delays,
)
from music_assistant.helpers.ffmpeg import (
    _build_filtergraph_args,
    _get_channel_conform_filter,
    get_ffmpeg_channel_args,
)
from tests.controllers.streams.multi_channel_rig import LEVEL, RATE, TONES, channel_tones, tone_pcm

if TYPE_CHECKING:
    from pathlib import Path

IR_ID = "a" * 32
OTHER_IR_ID = "b" * 32


def _format(channels: int, sample_rate: int = RATE) -> AudioFormat:
    return AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=sample_rate,
        bit_depth=32,
        channels=channels,
    )


def _params(
    dsp_filter: DSPFilter, channels: int, ir_dir: str = "/irs", irs: dict[str, Any] | None = None
) -> list[str | ComplexFilter]:
    return filter_to_ffmpeg_params(dsp_filter, _format(channels), ir_dir=ir_dir, irs=irs or {})


def _render(params: list[str | ComplexFilter], channels: int, pcm: bytes) -> np.ndarray[Any, Any]:
    """Run float PCM through the filters and return the output frames."""
    input_args, filter_args = _build_filtergraph_args(params)
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "f32le",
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
    out_channels = channels if channels > 1 else 2
    return np.frombuffer(result.stdout, "<f4").reshape(-1, out_channels)


def _source(channels: int, seconds: float = 1.0) -> tuple[bytes, np.ndarray[Any, Any]]:
    pcm = tone_pcm(channels, seconds)
    return pcm, np.frombuffer(pcm, "<f4").reshape(-1, channels)


def _levels(frames: np.ndarray[Any, Any]) -> list[float]:
    """Return the level of the own tone of each channel."""
    found = channel_tones(frames.astype("<f4").tobytes(), _format(frames.shape[1]))
    return [found[index].get(TONES[index], 0.0) for index in range(frames.shape[1])]


def _assert_others_untouched(
    source: np.ndarray[Any, Any], output: np.ndarray[Any, Any], changed: set[str]
) -> None:
    assert output.shape == source.shape
    for index, name in enumerate(STREAM_SPEAKERS[source.shape[1]]):
        if name not in changed:
            assert np.array_equal(output[:, index], source[:, index]), name


def _write_ir(path: Path, taps: list[list[float]], sample_rate: int = RATE) -> None:
    """Write an impulse response with one list of taps per channel."""
    frames = np.array(taps, dtype=np.float64).T
    with wave.open(str(path), "w") as wav:
        wav.setnchannels(frames.shape[1])
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes((frames * 32767).astype("<i2").tobytes())


def _impulse(length: int, at: int, value: float = 0.5) -> list[float]:
    taps = [0.0] * length
    taps[at] = value
    return taps


def _band(
    channel: AudioChannel, frequency: float, gain: float = -12.0, preamp: float = 0.0
) -> ParametricEQFilter:
    return ParametricEQFilter(
        enabled=True,
        preamp=preamp,
        bands=[
            ParametricEQBand(
                frequency=frequency,
                q=1.0,
                gain=gain,
                type=ParametricEQBandType.PEAK,
                channel=channel,
            )
        ],
    )


def _high_pass(channel: AudioChannel, frequency: float = 1000.0) -> HighLowPassFilter:
    return HighLowPassFilter(
        enabled=True,
        mode=HighLowPassMode.HIGH_PASS,
        frequency=frequency,
        slope=HighLowPassSlope.DB24,
        channel=channel,
    )


def _plan(filters: list[DSPFilter], channels: int, irs: list[dict[str, Any]]) -> Any:
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=True, filters=filters)
    mass.config.get_protocol_value.side_effect = lambda _id, _key, default=None: default
    mass.config.get_dsp_irs.return_value = irs
    mass.storage_path = "/storage"
    mass.room_correction.playing_profile.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    return audio.get_player_output_plan("player-1", _format(channels), _format(channels))


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize("speaker", ["FC", "LFE", "SR", "FL"])
def test_band_changes_only_its_speaker(channels: int, speaker: str) -> None:
    """A band set on one speaker cuts its tone and leaves the other speakers bit for bit."""
    index = STREAM_SPEAKERS[channels].index(speaker)
    pcm, source = _source(channels)
    params = _params(_band(AudioChannel(speaker), TONES[index]), channels)
    output = _render(params, channels, pcm)
    _assert_others_untouched(source, output, {speaker})
    assert _levels(output)[index] == pytest.approx(LEVEL * 10 ** (-12 / 20), rel=0.02)


@pytest.mark.parametrize("channels", [6, 8])
def test_high_pass_changes_only_its_speaker(channels: int) -> None:
    """A high pass set on one speaker removes its tone and leaves the others bit for bit."""
    pcm, source = _source(channels)
    output = _render(_params(_high_pass(AudioChannel.SL, 4000.0), channels), channels, pcm)
    _assert_others_untouched(source, output, {"SL"})
    assert _levels(output)[STREAM_SPEAKERS[channels].index("SL")] < LEVEL * 0.05


@pytest.mark.parametrize(
    ("channels", "speaker", "index"),
    [(6, "SL", 4), (6, "SR", 5), (8, "SL", 6), (8, "SR", 7), (8, "BL", 4), (8, "BR", 5)],
)
def test_surround_and_rear_pair_reach_their_channel(
    channels: int, speaker: str, index: int
) -> None:
    """The surround pair is channel 5 and 6 of 5.1 and 7 and 8 of 7.1, the rear pair 5 and 6 of 7.1."""
    pcm, source = _source(channels)
    output = _render(_params(_band(AudioChannel(speaker), TONES[index]), channels), channels, pcm)
    for other in range(channels):
        if other != index:
            assert np.array_equal(output[:, other], source[:, other]), other
    assert _levels(output)[index] == pytest.approx(LEVEL * 10 ** (-12 / 20), rel=0.02)


@pytest.mark.parametrize("channels", [6, 8])
def test_preamp_changes_only_its_speaker(channels: int) -> None:
    """A preamp set on one speaker sets its level and leaves the others bit for bit."""
    pcm, source = _source(channels)
    dsp_filter = ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.FC: -6.0})
    output = _render(_params(dsp_filter, channels), channels, pcm)
    _assert_others_untouched(source, output, {"FC"})
    assert _levels(output)[2] == pytest.approx(LEVEL * 10 ** (-6 / 20), rel=0.02)


def test_overall_preamp_reaches_every_speaker_next_to_a_speaker_preamp() -> None:
    """The preamp of the filter plays on every speaker, on top of a speaker's own preamp."""
    pcm, _source_frames = _source(6)
    dsp_filter = ParametricEQFilter(
        enabled=True, preamp=-6.0, per_channel_preamp={AudioChannel.LFE: -6.0}
    )
    levels = _levels(_render(_params(dsp_filter, 6), 6, pcm))
    expected = [LEVEL * 10 ** (-6 / 20)] * 6
    expected[3] = LEVEL * 10 ** (-12 / 20)
    assert levels == pytest.approx(expected, rel=0.02)


def test_preamp_per_channel_on_a_mono_item_plays_at_its_level() -> None:
    """A mono item plays on the front pair, each at the preamp of its speaker."""
    pcm, _source_frames = _source(1)
    dsp_filter = ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.FL: -6.0})
    # the output stage widens a mono item to the front pair ahead of the DSP
    widen = _get_channel_conform_filter(1, 2)
    assert widen is not None
    output = _render([widen, *_params(dsp_filter, 1)], 1, pcm)
    found = channel_tones(output.astype("<f4").tobytes(), _format(2))
    assert found == [
        pytest.approx({TONES[0]: LEVEL * 10 ** (-6 / 20)}, rel=0.02),
        pytest.approx({TONES[0]: LEVEL}, rel=0.02),
    ]


@pytest.mark.parametrize("channels", [6, 8])
def test_all_channel_high_pass_leaves_the_lfe_alone(channels: int) -> None:
    """A high pass on all channels filters every speaker but the LFE, which stays bit for bit."""
    pcm, source = _source(channels)
    output = _render(_params(_high_pass(AudioChannel.ALL, 4000.0), channels), channels, pcm)
    assert np.array_equal(output[:, 3], source[:, 3])
    levels = _levels(output)
    assert all(levels[index] < LEVEL * 0.1 for index in range(channels) if index != 3)


def test_high_pass_set_on_the_lfe_filters_the_lfe() -> None:
    """A high pass set on the LFE itself removes the LFE tone."""
    pcm, source = _source(6)
    output = _render(_params(_high_pass(AudioChannel.LFE, 4000.0), 6), 6, pcm)
    _assert_others_untouched(source, output, {"LFE"})
    assert _levels(output)[3] < LEVEL * 0.01


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize(
    ("band_type", "frequency"),
    [(ParametricEQBandType.HIGH_PASS, 4000.0), (ParametricEQBandType.LOW_PASS, 100.0)],
)
def test_all_channel_pass_band_leaves_the_lfe_alone(
    channels: int, band_type: ParametricEQBandType, frequency: float
) -> None:
    """A high or low pass band on all channels filters every speaker but the LFE."""
    pcm, source = _source(channels)
    dsp_filter = ParametricEQFilter(
        enabled=True,
        bands=[ParametricEQBand(frequency=frequency, q=0.707, type=band_type)],
    )
    output = _render(_params(dsp_filter, channels), channels, pcm)
    assert np.array_equal(output[:, 3], source[:, 3]), "the LFE changed"
    levels = _levels(output)
    assert max(levels[index] for index in range(channels) if index != 3) < LEVEL * 0.5


def test_pass_band_set_on_the_lfe_filters_the_lfe() -> None:
    """A high pass band set on the LFE itself removes the LFE tone."""
    pcm, source = _source(6)
    dsp_filter = ParametricEQFilter(
        enabled=True,
        bands=[
            ParametricEQBand(
                frequency=4000.0,
                q=0.707,
                type=ParametricEQBandType.HIGH_PASS,
                channel=AudioChannel.LFE,
            )
        ],
    )
    output = _render(_params(dsp_filter, 6), 6, pcm)
    _assert_others_untouched(source, output, {"LFE"})
    assert _levels(output)[3] < LEVEL * 0.1


def test_all_channel_band_reaches_the_lfe() -> None:
    """A band on all channels also plays on the LFE."""
    pcm, _source_frames = _source(6)
    output = _render(_params(_band(AudioChannel.ALL, TONES[3]), 6), 6, pcm)
    assert _levels(output)[3] == pytest.approx(LEVEL * 10 ** (-12 / 20), rel=0.02)


def test_filter_on_the_front_pair_plays_on_a_mono_stream() -> None:
    """A mono item plays on the front pair, so a band set on FL cuts its left speaker only."""
    pcm, _source_frames = _source(1)
    widen = _get_channel_conform_filter(1, 2)
    assert widen is not None
    widened = _render([widen], 1, pcm)
    output = _render([widen, *_params(_band(AudioChannel.FL, TONES[0]), 1)], 1, pcm)
    assert np.array_equal(output[:, 1], widened[:, 1])
    assert _levels(output)[0] == pytest.approx(LEVEL * 10 ** (-12 / 20), rel=0.02)


def test_trim_of_an_absent_speaker_keeps_a_mono_player_playing() -> None:
    """A mono item on a player set to one channel plays when only the centre has a trim."""
    pcm, _source_frames = _source(1)
    dsp_filter = ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.FC: -6.0})
    input_args, filter_args = _build_filtergraph_args(_params(dsp_filter, 1))
    command = [
        *("ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0"),
        *input_args,
        *filter_args,
        *("-ac", "1", "-f", "f32le", "pipe:1"),
    ]
    result = subprocess.run(command, input=pcm, capture_output=True, check=True)  # noqa: S603
    output = np.frombuffer(result.stdout, "<f4")
    assert np.abs(output).max() == pytest.approx(LEVEL, rel=0.01)


@pytest.mark.parametrize("channels", [1, 2])
def test_speaker_distances_delay_nothing_on_mono_or_stereo(channels: int) -> None:
    """A stereo stream and a mono item, which plays on the front pair, delay no speaker."""
    dsp_filter = SpeakerDistanceFilter(
        enabled=True, distances={AudioChannel.FL: 3.0, AudioChannel.FR: 2.5}
    )
    assert speaker_delays(dsp_filter, _format(channels)) == {}
    assert _params(dsp_filter, channels) == []


def test_all_channel_high_pass_on_stereo_names_no_channel() -> None:
    """A high pass on all channels of a stereo stream runs on the whole stream."""
    params = _params(_high_pass(AudioChannel.ALL), 2)
    assert params
    assert all(isinstance(param, str) and ":c=" not in param for param in params)


@pytest.mark.parametrize(
    ("dsp_filter", "channels"),
    [
        (_band(AudioChannel.FC, 1000.0), 2),
        (_band(AudioChannel.BL, 1000.0), 6),
        (_band(AudioChannel.UNKNOWN, 1000.0), 6),
        (_high_pass(AudioChannel.BR), 6),
        (_high_pass(AudioChannel.FC), 1),
        (SpeakerDistanceFilter(enabled=True, distances={AudioChannel.FC: 3.0}), 2),
        (ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.FC: -6.0}), 2),
        (ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.FC: -6.0}), 1),
        (ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.BL: -6.0}), 6),
    ],
)
def test_filter_on_a_speaker_the_stream_lacks_is_skipped(
    dsp_filter: DSPFilter, channels: int
) -> None:
    """A filter set on a speaker the stream does not carry plays nowhere and raises nothing."""
    assert _params(dsp_filter, channels) == []


def test_speaker_delays_follow_the_farthest_speaker() -> None:
    """Each speaker waits for the farthest one; a speaker without a distance is not delayed."""
    dsp_filter = SpeakerDistanceFilter(
        enabled=True,
        distances={
            AudioChannel.FL: 3.0,
            AudioChannel.FR: 3.0,
            AudioChannel.FC: 2.5,
            AudioChannel.BL: 1.5,
            AudioChannel.SL: 9.0,
        },
    )
    # 5.1 has no rear pair, so BL does not count there
    assert speaker_delays(dsp_filter, _format(6)) == {
        "FL": round(6.0 / SPEED_OF_SOUND_M_S * RATE),
        "FR": round(6.0 / SPEED_OF_SOUND_M_S * RATE),
        "FC": round(6.5 / SPEED_OF_SOUND_M_S * RATE),
    }
    assert speaker_delays(dsp_filter, _format(8)) == {
        "FL": round(6.0 / SPEED_OF_SOUND_M_S * RATE),
        "FR": round(6.0 / SPEED_OF_SOUND_M_S * RATE),
        "FC": round(6.5 / SPEED_OF_SOUND_M_S * RATE),
        "BL": round(7.5 / SPEED_OF_SOUND_M_S * RATE),
    }


@pytest.mark.parametrize("channels", [6, 8])
def test_speaker_distances_delay_by_whole_samples(channels: int) -> None:
    """Each delayed speaker plays its own samples later; the stream ends later by the largest delay."""
    dsp_filter = SpeakerDistanceFilter(
        enabled=True,
        distances={AudioChannel.FL: 3.0, AudioChannel.FC: 2.5, AudioChannel.SL: 1.5},
    )
    delays = speaker_delays(dsp_filter, _format(channels))
    assert delays == {"FC": 70, "SL": 210}
    pcm, source = _source(channels)
    output = _render(_params(dsp_filter, channels), channels, pcm)
    for index, name in enumerate(STREAM_SPEAKERS[channels]):
        delay = delays.get(name, 0)
        expected = np.concatenate([np.zeros(delay), source[:, index], np.zeros(210 - delay)])
        assert np.array_equal(output[:, index], expected), name


@pytest.mark.parametrize("channels", [6, 8])
def test_convolution_changes_only_its_speaker(tmp_path: Path, channels: int) -> None:
    """An impulse response on one speaker convolves that speaker and no other."""
    _write_ir(tmp_path / f"{IR_ID}.wav", [_impulse(64, 48)])
    dsp_filter = ConvolutionFilter(enabled=True, per_channel_irs={AudioChannel.SR: IR_ID})
    irs = {IR_ID: {"sample_rate": RATE, "channels": 1}}
    pcm, source = _source(channels)
    output = _render(_params(dsp_filter, channels, str(tmp_path), irs), channels, pcm)
    _assert_others_untouched(source, output, {"SR"})
    # irnorm plays the impulse at unity gain, so the speaker plays its own audio 48 samples later
    index = STREAM_SPEAKERS[channels].index("SR")
    np.testing.assert_allclose(output[48:, index], source[:-48, index], atol=1e-6)


def test_convolution_at_the_rate_of_the_impulse_response(tmp_path: Path) -> None:
    """An impulse response at another rate keeps the level of its speaker and the time of its tap."""
    # a tap at 96 kHz 1,000 samples in: 500 samples of the 48 kHz stream, no whole number of
    # periods of the centre tone
    _write_ir(tmp_path / f"{IR_ID}.wav", [_impulse(1024, 1000)], sample_rate=96000)
    dsp_filter = ConvolutionFilter(enabled=True, per_channel_irs={AudioChannel.FC: IR_ID})
    irs = {IR_ID: {"sample_rate": 96000, "channels": 1}}
    pcm, source = _source(6)
    output = _render(_params(dsp_filter, 6, str(tmp_path), irs), 6, pcm)
    _assert_others_untouched(source, output, {"FC"})
    assert _levels(output)[2] == pytest.approx(LEVEL, rel=0.01)
    middle = slice(RATE // 4, 3 * RATE // 4)
    shifted = source[RATE // 4 - 500 : 3 * RATE // 4 - 500, 2]
    np.testing.assert_allclose(output[middle, 2], shifted, atol=2e-3)


def test_stereo_impulse_response_on_a_speaker(tmp_path: Path) -> None:
    """A stereo file gives a left speaker its left, a right speaker its right, the centre both."""
    _write_ir(tmp_path / f"{IR_ID}.wav", [_impulse(64, 0), _impulse(64, 24)])
    dsp_filter = ConvolutionFilter(
        enabled=True,
        per_channel_irs={
            AudioChannel.SL: IR_ID,
            AudioChannel.SR: IR_ID,
            AudioChannel.FC: IR_ID,
        },
    )
    irs = {IR_ID: {"sample_rate": RATE, "channels": 2}}
    pcm, source = _source(6)
    output = _render(_params(dsp_filter, 6, str(tmp_path), irs), 6, pcm)
    _assert_others_untouched(source, output, {"SL", "SR", "FC"})
    np.testing.assert_allclose(output[:, 4], source[:, 4], atol=1e-6)
    np.testing.assert_allclose(output[24:, 5], source[:-24, 5], atol=1e-6)
    # the mix of two impulses 24 samples apart, the centre is not silenced
    centre = abs(np.cos(np.pi * TONES[2] * 24 / RATE))
    assert _levels(output)[2] == pytest.approx(LEVEL * centre, rel=0.02)


def test_speaker_branches_add_up_to_the_filtered_speakers(tmp_path: Path) -> None:
    """At full scale, each filtered speaker is its own source moved, and the others are dry."""
    _write_ir(tmp_path / f"{IR_ID}.wav", [_impulse(64, 10)])
    irs = {IR_ID: {"sample_rate": RATE, "channels": 1}}
    loud = np.frombuffer(tone_pcm(8), "<f4").reshape(-1, 8) * np.float32(0.99 / LEVEL)
    distances = SpeakerDistanceFilter(
        enabled=True, distances={AudioChannel.FL: 3.0, AudioChannel.SR: 1.0}
    )
    convolution = ConvolutionFilter(
        enabled=True, per_channel_irs={AudioChannel.SR: IR_ID, AudioChannel.FC: IR_ID}
    )
    params = [*_params(distances, 8), *_params(convolution, 8, str(tmp_path), irs)]
    output = _render(params, 8, loud.tobytes())[: len(loud)]
    delay = round(2.0 / SPEED_OF_SOUND_M_S * RATE)
    shifts = {"FC": 10, "SR": delay + 10}
    for index, name in enumerate(STREAM_SPEAKERS[8]):
        shift = shifts.get(name, 0)
        expected = np.concatenate([np.zeros(shift), loud[: len(loud) - shift, index]])
        if shift:
            np.testing.assert_allclose(output[:, index], expected, atol=1e-6, err_msg=name)
        else:
            assert np.array_equal(output[:, index], loud[:, index]), name
    assert np.abs(output).max() <= 0.99 + 1e-6


def test_joined_chains_each_read_the_stream_and_fill_their_channels(tmp_path: Path) -> None:
    """
    Chains that run side by side each put their channels where they are placed, as they are.

    Each chain keeps the impulse response it reads, whichever chain comes before it.
    """
    _write_ir(tmp_path / f"{IR_ID}.wav", [_impulse(64, 48)])
    _write_ir(tmp_path / "front.wav", [_impulse(64, 24), _impulse(64, 24)])
    irs = {IR_ID: {"sample_rate": RATE, "channels": 1}}
    convolution = ConvolutionFilter(enabled=True, per_channel_irs={AudioChannel.SR: IR_ID})
    pcm, source = _source(6)
    # the front pair 24 samples later, right before left
    front: list[str | ComplexFilter] = [
        "pan=stereo|c0=FL|c1=FR",
        ComplexFilter(
            body="afir=irnorm=1",
            inputs=[ComplexFilterInput(path=str(tmp_path / "front.wav"))],
        ),
    ]
    # the other speakers, the surround right 48 samples later
    others = [*_params(convolution, 6, str(tmp_path), irs), "pan=4c|c0=FC|c1=LFE|c2=BL|c3=BR"]

    output = _render([joined_chains_filter([(front, [5, 4]), (others, [0, 1, 2, 3])], 6)], 6, pcm)

    assert output.shape == source.shape
    for index, speaker in enumerate((2, 3, 4)):
        assert np.array_equal(output[:, index], source[:, speaker])
    np.testing.assert_allclose(output[48:, 3], source[:-48, 5], atol=1e-6)
    np.testing.assert_allclose(output[24:, 5], source[:-24, 0], atol=1e-6)
    np.testing.assert_allclose(output[24:, 4], source[:-24, 1], atol=1e-6)


def test_joined_chains_each_keep_every_extra_input_of_a_fragment(tmp_path: Path) -> None:
    """A fragment that reads two impulse responses reads its own two in each of the chains."""
    taps = {"FL": 12, "FR": 24, "FC": 36, "SR": 48}
    ir_ids = dict(zip(taps, (IR_ID, OTHER_IR_ID, "c" * 32, "d" * 32), strict=True))
    for speaker, tap in taps.items():
        _write_ir(tmp_path / f"{ir_ids[speaker]}.wav", [_impulse(64, tap)])
    irs = {ir_id: {"sample_rate": RATE, "channels": 1} for ir_id in ir_ids.values()}

    def convolved(*speakers: str) -> list[str | ComplexFilter]:
        convolution = ConvolutionFilter(
            enabled=True,
            per_channel_irs={AudioChannel(speaker): ir_ids[speaker] for speaker in speakers},
        )
        return _params(convolution, 6, str(tmp_path), irs)

    pcm, source = _source(6)
    front = [*convolved("FL", "FR"), "pan=stereo|c0=FL|c1=FR"]
    others = [*convolved("FC", "SR"), "pan=4c|c0=FC|c1=LFE|c2=BL|c3=BR"]

    joined = joined_chains_filter([(front, [0, 1]), (others, [2, 3, 4, 5])], 6)

    assert [extra.path for extra in joined.inputs] == [
        str(tmp_path / f"{ir_ids[speaker]}.wav") for speaker in taps
    ]
    assert [joined.body.count(f"{{in{index}}}") for index in range(5)] == [1, 1, 1, 1, 0]
    output = _render([joined], 6, pcm)
    assert output.shape == source.shape
    # each speaker plays later by the tap of its own impulse response
    for index, speaker in enumerate(STREAM_SPEAKERS[6]):
        tap = taps.get(speaker, 0)
        expected = np.concatenate([np.zeros(tap), source[: len(source) - tap, index]])
        np.testing.assert_allclose(output[:, index], expected, atol=1e-6, err_msg=speaker)


def test_boost_on_a_speaker_stays_under_the_limiter() -> None:
    """A speaker boosted past full scale stays boosted and under the ceiling of a limiter after it."""
    loud = (np.frombuffer(tone_pcm(6), "<f4") * np.float32(0.99 / LEVEL)).tobytes()
    boost = ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.FC: 6.0})
    limiter = SafetyLimiterFilter(enabled=True, ceiling=-2.0)
    output = _render([*_params(boost, 6), *_params(limiter, 6)], 6, loud)
    ceiling = 10 ** (-2.0 / 20)
    assert np.abs(output).max() <= ceiling * 1.01
    levels = _levels(output)
    # the limiter lowers every speaker alike, so the centre keeps its 6 dB over the others
    assert levels[2] / levels[0] == pytest.approx(10 ** (6.0 / 20), rel=0.05)


def test_stereo_ir_id_plays_on_stereo_and_is_skipped_on_multi_channel() -> None:
    """The impulse response of a stereo stream plays on stereo only."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id=IR_ID)
    irs = {IR_ID: {"sample_rate": RATE, "channels": 2}}
    params = _params(dsp_filter, 2, irs=irs)
    assert len(params) == 1
    assert isinstance(params[0], ComplexFilter)
    assert params[0].body == "afir=irnorm=1"
    assert _params(dsp_filter, 6, irs=irs) == []
    assert _params(dsp_filter, 8, irs=irs) == []


def test_convolution_ir_ids_follow_the_stream() -> None:
    """A 5.1 stream opens the files of its own speakers, a stereo stream the stereo file."""
    dsp_filter = ConvolutionFilter(
        enabled=True,
        ir_id=OTHER_IR_ID,
        per_channel_irs={AudioChannel.FC: IR_ID, AudioChannel.BL: "c" * 32},
    )
    assert convolution_ir_ids(dsp_filter, 6) == (IR_ID,)
    assert convolution_ir_ids(dsp_filter, 8) == (IR_ID, "c" * 32)
    assert convolution_ir_ids(dsp_filter, 2) == (OTHER_IR_ID,)


def test_plan_keeps_speaker_convolution_when_the_stereo_file_is_gone() -> None:
    """A missing stereo impulse response does not drop the impulse response of a speaker."""
    plan = _plan(
        [
            ConvolutionFilter(
                enabled=True, ir_id=OTHER_IR_ID, per_channel_irs={AudioChannel.FC: IR_ID}
            )
        ],
        6,
        [{"ir_id": IR_ID, "sample_rate": RATE, "channels": 1}],
    )
    assert any(isinstance(param, ComplexFilter) for param in plan.filter_params)


def test_plan_keeps_stereo_convolution_when_a_speaker_file_is_gone() -> None:
    """A missing impulse response of a speaker does not drop the stereo one on a stereo stream."""
    plan = _plan(
        [
            ConvolutionFilter(
                enabled=True, ir_id=IR_ID, per_channel_irs={AudioChannel.FC: OTHER_IR_ID}
            )
        ],
        2,
        [{"ir_id": IR_ID, "sample_rate": RATE, "channels": 2}],
    )
    assert any(
        isinstance(param, ComplexFilter) and param.body == "afir=irnorm=1"
        for param in plan.filter_params
    )


def test_plan_reports_speaker_delays_apart_from_the_filters() -> None:
    """The delays of the speaker distances are reported in milliseconds, not as a filter."""
    dsp_filter = SpeakerDistanceFilter(
        enabled=True, distances={AudioChannel.FL: 3.0, AudioChannel.SL: 1.5}
    )
    plan = _plan([dsp_filter], 6, [])
    dsp = plan.output_details.dsp
    assert dsp.filters == []
    assert dsp.speaker_delays_ms == {AudioChannel.SL: round(210 * 1000 / RATE, 2)}
    assert "adelay=delays=0S|0S|0S|0S|210S|0S" in plan.filter_params
    # on stereo the distances of these speakers delay nothing
    assert _plan([dsp_filter], 2, []).output_details.dsp.speaker_delays_ms == {}


@pytest.mark.parametrize("channels", [2, 6, 8])
def test_plan_plays_speaker_distances_on_5_1_and_7_1_only(channels: int) -> None:
    """The distances of the front pair delay a 5.1 or 7.1 stream and leave stereo untouched."""
    dsp_filter = SpeakerDistanceFilter(
        enabled=True, distances={AudioChannel.FL: 3.0, AudioChannel.FR: 2.5}
    )
    plan = _plan([dsp_filter], channels, [])
    dsp = plan.output_details.dsp
    assert dsp.filters == []
    if channels == 2:
        assert plan.filter_params == []
        assert dsp.speaker_delays_ms == {}
    else:
        assert plan.filter_params == ["adelay=delays=0S|70S" + "|0S" * (channels - 2)]
        assert dsp.speaker_delays_ms == {AudioChannel.FR: round(70000 / RATE, 2)}


def test_mono_item_on_a_one_channel_output_has_no_front_pair() -> None:
    """A mono item that goes out in one channel plays without the settings of a front speaker."""
    eq = ParametricEQFilter(
        enabled=True,
        preamp=-3.0,
        per_channel_preamp={AudioChannel.FL: -6.0},
        bands=[
            ParametricEQBand(
                frequency=1000.0,
                q=1.0,
                gain=-12.0,
                type=ParametricEQBandType.PEAK,
                channel=AudioChannel.FR,
            )
        ],
    )
    distances = SpeakerDistanceFilter(
        enabled=True, distances={AudioChannel.FL: 2.5, AudioChannel.FR: 3.0}
    )
    plan = _plan([eq, _high_pass(AudioChannel.FL), distances], 1, [])
    assert plan.filter_params == ["volume=-3.0dB"]
    assert plan.output_details.dsp.speaker_delays_ms == {}

    pcm, _source_frames = _source(1)
    input_args, filter_args = _build_filtergraph_args(plan.filter_params)
    command = [
        *("ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0"),
        *input_args,
        *filter_args,
        *("-ac", "1", "-f", "f32le", "pipe:1"),
    ]
    result = subprocess.run(command, input=pcm, capture_output=True, check=True)  # noqa: S603
    output = np.frombuffer(result.stdout, "<f4")
    assert np.abs(output).max() == pytest.approx(LEVEL * 10 ** (-3 / 20), rel=0.01)


def test_mono_item_on_a_stereo_output_keeps_its_front_pair() -> None:
    """A mono item that goes out in stereo plays with the settings of the front speakers."""
    eq = ParametricEQFilter(enabled=True, per_channel_preamp={AudioChannel.FL: -6.0})
    distances = SpeakerDistanceFilter(
        enabled=True, distances={AudioChannel.FL: 3.0, AudioChannel.FR: 2.5}
    )
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True, filters=[eq, distances]
    )
    mass.config.get_protocol_value.side_effect = lambda _id, _key, default=None: default
    mass.config.get_dsp_irs.return_value = []
    mass.storage_path = "/storage"
    mass.room_correction.playing_profile.return_value = None
    plan = StreamsAudio(cast("Any", mass)).get_player_output_plan(
        "player-1", _format(1), _format(2)
    )
    # a stereo output plays no speaker distances
    assert plan.filter_params == [f"pan=stereo|FL={10 ** (-6 / 20)}*FL|FR=FR"]
    assert plan.output_details.dsp.speaker_delays_ms == {}
