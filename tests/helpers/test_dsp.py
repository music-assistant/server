"""Tests for the DSP helpers."""

import math
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from music_assistant_models.dsp import (
    AudioChannel,
    BalanceFilter,
    CompressorFilter,
    ConvolutionFilter,
    CrossfeedFilter,
    GainFilter,
    HighLowPassFilter,
    HighLowPassMode,
    HighLowPassSlope,
    ParametricEQBand,
    ParametricEQBandType,
    ParametricEQFilter,
    SafetyLimiterFilter,
    StereoWidthFilter,
    ToneControlFilter,
    TransposeFilter,
)
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.constants import CACHE_ATTR_LIBSOXR_PRESENT
from music_assistant.helpers import dsp
from music_assistant.helpers.dsp import (
    ComplexFilter,
    ComplexFilterInput,
    RoomCorrectionStage,
    VirtualBass,
    filter_to_ffmpeg_params,
    room_correction_params,
    virtual_bass_params,
)
from music_assistant.helpers.ffmpeg import (
    _build_filtergraph_args,
    get_ffmpeg_args,
    get_ffmpeg_resample_filter,
)

INPUT_FORMAT = AudioFormat(sample_rate=48000)
MONO_INPUT_FORMAT = AudioFormat(sample_rate=48000, channels=1)
IR_DIR = "/irs"
SOXR = "aresample=resampler=soxr:precision=30"


@pytest.fixture
def libsoxr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the server resample as with an ffmpeg that has libsoxr."""
    monkeypatch.setattr(
        dsp, "get_global_cache_value", lambda key: key == CACHE_ATTR_LIBSOXR_PRESENT
    )


def test_gain_filter() -> None:
    """Test that a gain filter maps to a volume filter in dB."""
    dsp_filter = GainFilter(enabled=True, gain=5.5)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "volume=5.5dB"
    ]
    dsp_filter = GainFilter(enabled=True, gain=-15.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "volume=-15.0dB"
    ]


def test_gain_filter_zero_is_passthrough() -> None:
    """Test that a gain filter with 0 dB gain emits no ffmpeg filter."""
    dsp_filter = GainFilter(enabled=True, gain=0.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_balance_filter_right() -> None:
    """Test that balance towards the right attenuates only the left channel."""
    dsp_filter = BalanceFilter(enabled=True, balance=40)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "pan=stereo|FL=0.6*FL|FR=FR"
    ]


def test_balance_filter_left() -> None:
    """Test that balance towards the left attenuates only the right channel."""
    dsp_filter = BalanceFilter(enabled=True, balance=-40)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "pan=stereo|FL=FL|FR=0.6*FR"
    ]


def test_balance_filter_full_deflection_mutes_opposite_channel() -> None:
    """Test that full balance deflection fully mutes the opposite channel."""
    dsp_filter = BalanceFilter(enabled=True, balance=100)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "pan=stereo|FL=0.0*FL|FR=FR"
    ]


def test_balance_filter_zero_is_passthrough() -> None:
    """Test that a centered balance filter emits no ffmpeg filter."""
    dsp_filter = BalanceFilter(enabled=True, balance=0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_balance_filter_mono_right() -> None:
    """Test that balance towards the right widens a mono source and attenuates the left."""
    dsp_filter = BalanceFilter(enabled=True, balance=40)
    assert filter_to_ffmpeg_params(dsp_filter, MONO_INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "pan=stereo|FL=0.6*c0|FR=c0"
    ]


def test_balance_filter_mono_left() -> None:
    """Test that balance towards the left widens a mono source and attenuates the right."""
    dsp_filter = BalanceFilter(enabled=True, balance=-40)
    assert filter_to_ffmpeg_params(dsp_filter, MONO_INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "pan=stereo|FL=c0|FR=0.6*c0"
    ]


def test_balance_filter_mono_full_deflection_mutes_opposite_channel() -> None:
    """Test that full balance deflection fully mutes the opposite channel on a mono source."""
    dsp_filter = BalanceFilter(enabled=True, balance=100)
    assert filter_to_ffmpeg_params(dsp_filter, MONO_INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "pan=stereo|FL=0.0*c0|FR=c0"
    ]


def test_balance_filter_mono_keeps_the_level_of_a_centered_one() -> None:
    """Test that leaving the centre on a mono source does not change the favoured channel."""
    dsp_filter = BalanceFilter(enabled=True, balance=40)
    params = filter_to_ffmpeg_params(dsp_filter, MONO_INPUT_FORMAT, ir_dir=IR_DIR, irs={})
    input_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16, channels=1
    )
    output_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=48000, bit_depth=16, channels=2
    )

    args = get_ffmpeg_args(input_format, output_format, [*params])

    # the output stage widens the mono source at unity, which the balance must not undo
    assert args[args.index("-af") + 1] == "pan=stereo|c0=c0|c1=c0,pan=stereo|FL=0.6*c0|FR=c0"


def test_balance_filter_mono_zero_is_passthrough() -> None:
    """Test that a centered balance filter emits no ffmpeg filter on a mono source."""
    dsp_filter = BalanceFilter(enabled=True, balance=0)
    assert filter_to_ffmpeg_params(dsp_filter, MONO_INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_transpose_filter_octaves() -> None:
    """Test that a full octave transpose halves or doubles the pitch ratio."""
    assert filter_to_ffmpeg_params(
        TransposeFilter(enabled=True, semitones=12.0), INPUT_FORMAT, ir_dir=IR_DIR, irs={}
    ) == ["rubberband=pitch=2.0:formant=preserved:pitchq=quality:window=long"]
    assert filter_to_ffmpeg_params(
        TransposeFilter(enabled=True, semitones=-12.0), INPUT_FORMAT, ir_dir=IR_DIR, irs={}
    ) == ["rubberband=pitch=0.5:formant=preserved:pitchq=quality:window=long"]


def test_transpose_filter_fractional_semitones() -> None:
    """Test that a fractional transpose is supported (e.g. A=432Hz concert pitch)."""
    dsp_filter = TransposeFilter(enabled=True, semitones=-0.318)
    params = filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={})
    assert len(params) == 1
    assert isinstance(params[0], str)
    pitch, _, options = params[0].removeprefix("rubberband=pitch=").partition(":")
    assert math.isclose(float(pitch), 0.98183, rel_tol=1e-4)
    assert options == "formant=preserved:pitchq=quality:window=long"


def test_transpose_filter_zero_is_passthrough() -> None:
    """Test that a transpose filter of 0 semitones emits no ffmpeg filter."""
    dsp_filter = TransposeFilter(enabled=True, semitones=0.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_stereo_width_filter_wide() -> None:
    """Test that a widened stereo width maps to an extrastereo filter."""
    dsp_filter = StereoWidthFilter(enabled=True, width=1.5)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "extrastereo=m=1.5:c=0"
    ]


def test_stereo_width_filter_does_not_clip_internally() -> None:
    """Test that widening never uses the internal clipping extrastereo enables by default."""
    for width in (0.0, 0.5, 1.5, 2.0):
        dsp_filter = StereoWidthFilter(enabled=True, width=width)
        params = filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={})
        assert params == [f"extrastereo=m={width}:c=0"]


def test_stereo_width_filter_mono() -> None:
    """Test that zero width collapses the side signal to mono."""
    dsp_filter = StereoWidthFilter(enabled=True, width=0.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "extrastereo=m=0.0:c=0"
    ]


def test_stereo_width_filter_neutral_is_passthrough() -> None:
    """Test that a unity stereo width emits no ffmpeg filter."""
    dsp_filter = StereoWidthFilter(enabled=True, width=1.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_stereo_width_filter_mono_is_skipped() -> None:
    """Test that stereo width is skipped on a mono source (stereo-only operation)."""
    dsp_filter = StereoWidthFilter(enabled=True, width=1.5)
    mono_format = AudioFormat(sample_rate=48000, channels=1)
    assert filter_to_ffmpeg_params(dsp_filter, mono_format, ir_dir=IR_DIR, irs={}) == []


def test_crossfeed_filter() -> None:
    """Test that a crossfeed filter maps to an ffmpeg crossfeed filter."""
    dsp_filter = CrossfeedFilter(enabled=True, strength=0.35, soundstage=0.6)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "crossfeed=strength=0.35:range=0.6:level_in=1"
    ]


def test_crossfeed_filter_mono_is_skipped() -> None:
    """Test that crossfeed is skipped on a mono source (stereo-only operation)."""
    dsp_filter = CrossfeedFilter(enabled=True, strength=0.2, soundstage=0.5)
    mono_format = AudioFormat(sample_rate=48000, channels=1)
    assert filter_to_ffmpeg_params(dsp_filter, mono_format, ir_dir=IR_DIR, irs={}) == []


def test_tone_control_filter() -> None:
    """Test that tone control levels map to equalizer filters, omitting zero levels."""
    dsp_filter = ToneControlFilter(enabled=True, bass_level=4.0, mid_level=0.0, treble_level=-2.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "equalizer=frequency=100:width=200:width_type=h:gain=4.0",
        "equalizer=frequency=9000:width=18000:width_type=h:gain=-2.0",
    ]


def test_tone_control_filter_neutral_is_passthrough() -> None:
    """Test that a tone control filter with all levels at 0 emits no ffmpeg filter."""
    dsp_filter = ToneControlFilter(enabled=True, bass_level=0.0, mid_level=0.0, treble_level=0.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_parametric_eq_preamp() -> None:
    """Test that a parametric EQ preamp maps to a volume filter."""
    dsp_filter = ParametricEQFilter(enabled=True, preamp=-3.0, per_channel_preamp={}, bands=[])
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "volume=-3.0dB"
    ]


def test_parametric_eq_per_channel_preamp() -> None:
    """Test that per-channel preamp maps to a pan filter with linear per-channel gains."""
    dsp_filter = ParametricEQFilter(
        enabled=True,
        preamp=0.0,
        per_channel_preamp={AudioChannel.FL: -6.0},
        bands=[],
    )
    expected_gain = 10 ** (-6.0 / 20)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        f"pan=stereo|FL={expected_gain}*FL|FR=FR"
    ]


def test_parametric_eq_preamp_keeps_a_surround_layout() -> None:
    """A per-channel preamp on 5.1 changes the front pair and copies the other channels."""
    dsp_filter = ParametricEQFilter(
        enabled=True,
        preamp=0.0,
        per_channel_preamp={AudioChannel.FL: -6.0},
        bands=[],
    )
    surround = AudioFormat(sample_rate=48000, channels=6)
    expected_gain = 10 ** (-6.0 / 20)
    params = filter_to_ffmpeg_params(dsp_filter, surround, ir_dir=IR_DIR, irs={})
    assert params == [f"pan=5.1|FL={expected_gain}*FL|FR=FR|FC=FC|LFE=LFE|BL=BL|BR=BR"]
    assert "pan=stereo" not in params[0]


def test_parametric_eq_peak_band() -> None:
    """Test that an enabled peak band maps to a biquad filter with cookbook coefficients."""
    band = ParametricEQBand(
        frequency=1000.0,
        q=1.0,
        gain=3.0,
        type=ParametricEQBandType.PEAK,
        enabled=True,
        channel=AudioChannel.FL,
    )
    dsp_filter = ParametricEQFilter(enabled=True, per_channel_preamp={}, bands=[band])

    a = math.sqrt(10 ** (3.0 / 20))
    w_0 = 2 * math.pi * 1000.0 / 48000
    alpha = math.sin(w_0) / 2
    b0 = 1 + alpha * a
    b1 = -2 * math.cos(w_0)
    b2 = 1 - alpha * a
    a0 = 1 + alpha / a
    a1 = -2 * math.cos(w_0)
    a2 = 1 - alpha / a
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}:c=FL"
    ]


def test_parametric_eq_disabled_band_skipped() -> None:
    """Test that disabled parametric EQ bands are skipped."""
    band = ParametricEQBand(enabled=False, gain=6.0)
    dsp_filter = ParametricEQFilter(enabled=True, per_channel_preamp={}, bands=[band])
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def _expected_pass_section(mode: HighLowPassMode, frequency: float, q: float) -> str:
    """Build the expected cookbook biquad string for one high/low-pass section."""
    w_0 = 2 * math.pi * frequency / INPUT_FORMAT.sample_rate
    alpha = math.sin(w_0) / (2 * q)
    if mode == HighLowPassMode.HIGH_PASS:
        b0 = (1 + math.cos(w_0)) / 2
        b1 = -(1 + math.cos(w_0))
        b2 = (1 + math.cos(w_0)) / 2
    else:
        b0 = (1 - math.cos(w_0)) / 2
        b1 = 1 - math.cos(w_0)
        b2 = (1 - math.cos(w_0)) / 2
    a0 = 1 + alpha
    a1 = -2 * math.cos(w_0)
    a2 = 1 - alpha
    return f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}"


def test_high_low_pass_12db_single_section() -> None:
    """Test that a 12 dB/octave high-pass is a single Butterworth biquad at Q=1/sqrt(2)."""
    dsp_filter = HighLowPassFilter(
        enabled=True, mode=HighLowPassMode.HIGH_PASS, frequency=100.0, slope=HighLowPassSlope.DB12
    )
    q = 1 / (2 * math.cos(math.pi / 4))
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        _expected_pass_section(HighLowPassMode.HIGH_PASS, 100.0, q)
    ]


def test_high_low_pass_24db_two_sections() -> None:
    """Test that a 24 dB/octave low-pass is two sections with the 4th-order Butterworth Qs."""
    dsp_filter = HighLowPassFilter(
        enabled=True, mode=HighLowPassMode.LOW_PASS, frequency=8000.0, slope=HighLowPassSlope.DB24
    )
    qs = [1 / (2 * math.cos(math.pi * (2 * k + 1) / 8)) for k in range(2)]
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        _expected_pass_section(HighLowPassMode.LOW_PASS, 8000.0, q) for q in qs
    ]


def test_high_low_pass_48db_has_four_sections() -> None:
    """Test that a 48 dB/octave filter is a cascade of four biquad sections."""
    dsp_filter = HighLowPassFilter(
        enabled=True, mode=HighLowPassMode.HIGH_PASS, frequency=40.0, slope=HighLowPassSlope.DB48
    )
    params = filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={})
    assert len(params) == 4
    assert all(isinstance(p, str) and p.startswith("biquad=") for p in params)


def test_high_low_pass_mode_changes_coefficients() -> None:
    """Test that high-pass and low-pass at identical settings produce different coefficients."""
    high = HighLowPassFilter(
        enabled=True, mode=HighLowPassMode.HIGH_PASS, frequency=1000.0, slope=HighLowPassSlope.DB12
    )
    low = HighLowPassFilter(
        enabled=True, mode=HighLowPassMode.LOW_PASS, frequency=1000.0, slope=HighLowPassSlope.DB12
    )
    assert filter_to_ffmpeg_params(
        high, INPUT_FORMAT, ir_dir=IR_DIR, irs={}
    ) != filter_to_ffmpeg_params(low, INPUT_FORMAT, ir_dir=IR_DIR, irs={})


def test_safety_limiter_filter() -> None:
    """Test that a safety limiter maps to an in-chain alimiter at the given ceiling."""
    dsp_filter = SafetyLimiterFilter(enabled=True, ceiling=-2.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        "alimiter=limit=-2.0dB:level=false:asc=true:latency=true"
    ]


def test_compressor_filter() -> None:
    """Test that a compressor maps to acompressor with dB/ms/ratio values."""
    dsp_filter = CompressorFilter(
        enabled=True,
        threshold=-18.0,
        ratio=2.0,
        attack=20.0,
        release=250.0,
        knee=9.0,
        makeup=0.0,
    )
    expected = (
        "acompressor=threshold=-18.0dB:ratio=2.0:attack=20.0:release=250.0"
        f":knee={10 ** (9.0 / 20)}:makeup=0.0dB"
    )
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [expected]


def test_compressor_unity_ratio_is_passthrough() -> None:
    """Test that a compressor which compresses nothing and adds no gain emits no filter."""
    dsp_filter = CompressorFilter(enabled=True, ratio=1.0, makeup=0.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_compressor_unity_ratio_keeps_makeup_gain() -> None:
    """Test that make-up gain still applies at unity ratio, rather than being dropped."""
    dsp_filter = CompressorFilter(enabled=True, ratio=1.0, makeup=6.0)
    params = filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={})
    assert len(params) == 1
    assert isinstance(params[0], str)
    assert ":makeup=6.0dB" in params[0]


def test_compressor_knee_db_maps_to_linear_factor() -> None:
    """Test that a knee width in dB maps to acompressor's linear knee factor."""
    # 0 dB is a hard knee, acompressor's minimum knee factor of 1.0
    hard_knee = CompressorFilter(enabled=True, knee=0.0)
    hard_params = filter_to_ffmpeg_params(hard_knee, INPUT_FORMAT, ir_dir=IR_DIR, irs={})
    assert isinstance(hard_params[0], str)
    assert ":knee=1.0:" in hard_params[0]
    # 18 dB maps to ~7.94, just under acompressor's maximum knee factor of 8
    soft_knee = CompressorFilter(enabled=True, knee=18.0)
    soft_params = filter_to_ffmpeg_params(soft_knee, INPUT_FORMAT, ir_dir=IR_DIR, irs={})
    assert isinstance(soft_params[0], str)
    assert f":knee={10 ** (18.0 / 20)}:" in soft_params[0]


@pytest.mark.usefixtures("libsoxr")
def test_convolution_is_skipped_on_a_surround_stream() -> None:
    """A stereo impulse response would drop the other channels, so 5.1 skips it."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="abc123")
    surround = AudioFormat(sample_rate=48000, channels=6)
    assert filter_to_ffmpeg_params(dsp_filter, surround, ir_dir=IR_DIR, irs={}) == []


@pytest.mark.usefixtures("libsoxr")
def test_convolution_filter() -> None:
    """Test that a convolution filter maps to an afir fragment pulling in the IR."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="abc123")
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        ComplexFilter(
            body="afir=irnorm=1",
            inputs=[ComplexFilterInput(path="/irs/abc123.wav", filters=f"{SOXR}:osr=48000")],
        )
    ]


@pytest.mark.usefixtures("libsoxr")
def test_convolution_filter_with_gain() -> None:
    """Test that a non-zero convolution gain appends a trailing volume filter."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="abc123", gain=3.0)
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == [
        ComplexFilter(
            body="afir=irnorm=1",
            inputs=[ComplexFilterInput(path="/irs/abc123.wav", filters=f"{SOXR}:osr=48000")],
        ),
        "volume=3.0dB",
    ]


@pytest.mark.usefixtures("libsoxr")
def test_convolution_filter_convolves_a_faster_stream_at_its_ir_rate() -> None:
    """Test that a stream above the IR's rate is convolved at the IR's rate."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="abc123")
    stream_format = AudioFormat(sample_rate=96000)
    irs = {"abc123": {"sample_rate": 48000}}
    assert filter_to_ffmpeg_params(dsp_filter, stream_format, ir_dir=IR_DIR, irs=irs) == [
        f"{SOXR}:osr=48000",
        ComplexFilter(
            body="afir=irnorm=1",
            inputs=[ComplexFilterInput(path="/irs/abc123.wav", filters=f"{SOXR}:osr=48000")],
        ),
        f"{SOXR}:osr=96000",
    ]


@pytest.mark.parametrize("soxr_present", [True, False])
def test_convolution_resamples_a_stream_as_the_rest_of_the_server_does(
    monkeypatch: pytest.MonkeyPatch, soxr_present: bool
) -> None:
    """The stream goes to the IR's rate and back with the resampler of the output stage."""
    monkeypatch.setattr(
        dsp,
        "get_global_cache_value",
        lambda key: soxr_present and key == CACHE_ATTR_LIBSOXR_PRESENT,
    )
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="abc123")
    stream_format = AudioFormat(sample_rate=96000, bit_depth=32)
    ir_format = AudioFormat(sample_rate=48000, bit_depth=32)
    irs = {"abc123": {"sample_rate": 48000}}

    params = filter_to_ffmpeg_params(dsp_filter, stream_format, ir_dir=IR_DIR, irs=irs)

    assert [params[0], params[2]] == [
        get_ffmpeg_resample_filter(stream_format, ir_format),
        get_ffmpeg_resample_filter(ir_format, stream_format),
    ]


def test_convolution_filter_ir_path_is_not_escaped() -> None:
    """Test that the IR path is passed through verbatim, quoting characters and all."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="abc123")
    params = filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir="/it's a dir", irs={})
    assert isinstance(params[0], ComplexFilter)
    assert params[0].inputs[0].path == "/it's a dir/abc123.wav"


def test_convolution_filter_empty_ir_id_skipped() -> None:
    """Test that a convolution filter with no impulse response selected is a no-op."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="")
    assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def test_convolution_filter_unsafe_ir_id_skipped() -> None:
    """Test that an ir_id outside the id format (path traversal attempt) is skipped."""
    # uppercase, accented and full-width characters all pass str.isalnum()
    for ir_id in ("../../etc/passwd", "ABC123", "abc\xe9", "\uff11\uff12\uff13"):
        dsp_filter = ConvolutionFilter(enabled=True, ir_id=ir_id)
        assert filter_to_ffmpeg_params(dsp_filter, INPUT_FORMAT, ir_dir=IR_DIR, irs={}) == []


def _run_ffmpeg(
    params: Sequence[str | ComplexFilter], audio: np.ndarray, tmp_path: Path
) -> np.ndarray:
    """Run audio at 48 kHz through a filter chain with the real ffmpeg and return the result."""
    source, result = tmp_path / "in.wav", tmp_path / "out.wav"
    sf.write(source, audio, 48000, subtype="FLOAT")
    input_args, filter_args = _build_filtergraph_args(list(params))
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(source),
            *input_args,
            *filter_args,
            "-c:a",
            "pcm_f32le",
            str(result),
        ],
        check=True,
        capture_output=True,
    )
    output, _ = sf.read(result, dtype="float32", always_2d=True)
    return np.asarray(output)


def test_room_correction_cancels_its_delay_and_keeps_the_stream_length(tmp_path: Path) -> None:
    """An impulse comes out at its own sample, and the last one still plays out at the end."""
    delay, length = 2880, 48000
    taps = np.zeros((delay + 200, 2), dtype=np.float32)
    taps[delay] = 1.0
    taps[delay + 100] = 0.25
    sf.write(tmp_path / "ir.wav", taps, 48000, subtype="FLOAT")
    audio = np.zeros((length, 2), dtype=np.float32)
    audio[0] = audio[length - 200] = 1.0
    stage = RoomCorrectionStage(str(tmp_path / "ir.wav"), 48000, 2, delay=delay)

    output = _run_ffmpeg(room_correction_params(stage, INPUT_FORMAT), audio, tmp_path)

    expected = np.zeros(length, dtype=np.float32)
    expected[[0, length - 200]] = 1.0
    expected[[100, length - 100]] = 0.25
    assert output.shape == (length, 2)
    np.testing.assert_allclose(output[:, 0], expected, atol=1e-6)


def test_mono_room_correction_keeps_both_sides_of_a_stereo_stream(tmp_path: Path) -> None:
    """One channel of taps plays on each side separately, at its own level."""
    taps = np.zeros((200, 1), dtype=np.float32)
    taps[0] = 1.0
    sf.write(tmp_path / "ir.wav", taps, 48000, subtype="FLOAT")
    audio = np.zeros((4800, 2), dtype=np.float32)
    audio[100, 0] = 1.0
    stage = RoomCorrectionStage(str(tmp_path / "ir.wav"), 48000, 1)

    output = _run_ffmpeg(room_correction_params(stage, INPUT_FORMAT), audio, tmp_path)

    np.testing.assert_allclose(output, audio, atol=1e-6)


def test_true_stereo_room_correction_mixes_each_side_into_the_other() -> None:
    """Four channel taps convolve L, R, R, L and sum each side's direct and cross path."""
    stage = RoomCorrectionStage("/rc/correction.wav", 48000, 4)

    assert room_correction_params(stage, INPUT_FORMAT) == [
        "pan=4c|c0=c0|c1=c1|c2=c1|c3=c0",
        ComplexFilter(
            body="afir=irnorm=-1", inputs=[ComplexFilterInput(path="/rc/correction.wav")]
        ),
        "pan=stereo|c0=c0+c2|c1=c1+c3",
    ]


@pytest.mark.parametrize("soxr_present", [True, False])
def test_room_correction_resamples_a_stream_as_the_rest_of_the_server_does(
    monkeypatch: pytest.MonkeyPatch, soxr_present: bool
) -> None:
    """The stream goes to the rate of the taps and back with the resampler of the output stage."""
    monkeypatch.setattr(
        dsp,
        "get_global_cache_value",
        lambda key: soxr_present and key == CACHE_ATTR_LIBSOXR_PRESENT,
    )
    stream_format = AudioFormat(sample_rate=96000, bit_depth=32)
    taps_format = AudioFormat(sample_rate=48000, bit_depth=32)
    stage = RoomCorrectionStage("/rc/correction.wav", 48000, 2)

    params = room_correction_params(stage, stream_format)

    assert [params[0], params[-1]] == [
        get_ffmpeg_resample_filter(stream_format, taps_format),
        get_ffmpeg_resample_filter(taps_format, stream_format),
    ]


def _tone(freq: float, level: float = 0.25, seconds: float = 2.0) -> np.ndarray:
    """Return a mono sine at 48 kHz."""
    return level * np.sin(2 * np.pi * freq * np.arange(int(seconds * 48000)) / 48000)


def _tone_db(audio: np.ndarray, freq: float) -> float:
    """Return the peak level of a tone in the second half of 48 kHz audio."""
    part = audio[len(audio) // 2 :]
    window = np.hanning(len(part))
    wave = np.exp(-2j * np.pi * freq * np.arange(len(part)) / 48000)
    return float(20 * np.log10(2 * abs(np.sum(part * window * wave)) / np.sum(window) + 1e-12))


@pytest.mark.parametrize("channels", [1, 2])
def test_virtual_bass_adds_overtones_to_a_deep_note(channels: int, tmp_path: Path) -> None:
    """A 50 Hz note stays and its overtones above the cutoff come, with nothing between them."""
    audio = np.column_stack([_tone(50)] * channels).astype(np.float32)

    output = _run_ffmpeg(virtual_bass_params(VirtualBass(120.0), 48000, channels), audio, tmp_path)

    assert output.shape == audio.shape
    for channel in output.T:
        assert _tone_db(channel, 50) == pytest.approx(-12.0, abs=0.1)
        assert [_tone_db(channel, freq) for freq in (150, 200, 250)] == pytest.approx(
            [-27.0, -28.0, -32.5], abs=1.0
        )
        assert max(_tone_db(channel, freq) for freq in (175, 225, 1000)) < -80.0


@pytest.mark.parametrize("cutoff", [80.0, 250.0])
def test_virtual_bass_keeps_higher_notes_and_silence_as_they_are(
    cutoff: float, tmp_path: Path
) -> None:
    """Notes well above the cutoff come out on their side and at their sample, silence silent."""
    audio = np.zeros((96000, 2), dtype=np.float32)
    # each burst rises and falls slowly, which keeps it free of deep notes
    burst = np.hanning(24000) * _tone(4000, seconds=0.5)
    audio[24000:48000, 0] = burst
    audio[60000:84000, 1] = 0.5 * burst
    params = virtual_bass_params(VirtualBass(cutoff), 48000, 2)

    output = _run_ffmpeg(params, audio, tmp_path)
    silence = _run_ffmpeg(params, 0 * audio, tmp_path)

    assert output.shape == audio.shape
    np.testing.assert_allclose(output, audio, atol=1e-4)
    np.testing.assert_array_equal(silence, 0 * audio)


def test_virtual_bass_plays_its_overtones_to_the_end_of_the_stream(tmp_path: Path) -> None:
    """The end of a track that stops on a deep note has no hole."""
    note = _tone(50)
    audio = np.column_stack([note, note]).astype(np.float32)

    output = _run_ffmpeg(virtual_bass_params(VirtualBass(120.0), 48000, 2), audio, tmp_path)

    # the time the overtones lag at this cutoff, and the same part of the note one period before
    last, before = output[-590:, 0], output[-1550:-960, 0]
    assert np.std(last) == pytest.approx(np.std(before), rel=0.1)


def test_virtual_bass_stays_out_of_more_than_two_channels() -> None:
    """A stream with more than two channels plays without virtual bass."""
    assert virtual_bass_params(VirtualBass(120.0), 48000, 6) == []
    assert virtual_bass_params(VirtualBass(120.0), 48000, 2)


@pytest.mark.parametrize("stream_rate", [48000, 96000])
def test_room_correction_plays_its_virtual_bass_ahead_of_the_taps_at_their_rate(
    stream_rate: int,
) -> None:
    """Virtual bass runs between the resampler of the stage and its convolution."""
    plain = RoomCorrectionStage("/rc/correction.wav", 48000, 2, delay=2880, gain_db=-3.0)
    virtual_bass = VirtualBass(120.0)
    stream_format = AudioFormat(sample_rate=stream_rate, channels=2)

    params = room_correction_params(replace(plain, virtual_bass=virtual_bass), stream_format)

    before = room_correction_params(plain, stream_format)
    at = 0 if stream_rate == 48000 else 1
    assert params == [*before[:at], *virtual_bass_params(virtual_bass, 48000, 2), *before[at:]]


def test_room_correction_with_virtual_bass_keeps_the_timing_of_the_stream(tmp_path: Path) -> None:
    """The delay of the taps and that of the overtones both leave the stream in place."""
    taps = np.zeros((4096, 2), dtype=np.float32)
    taps[2880] = 1.0
    sf.write(tmp_path / "taps.wav", taps, 48000, subtype="FLOAT")
    note = _tone(50) + _tone(1000, 0.1)
    audio = np.column_stack([note, note]).astype(np.float32)
    virtual_bass = VirtualBass(120.0)
    stage = RoomCorrectionStage(
        str(tmp_path / "taps.wav"), 48000, 2, delay=2880, virtual_bass=virtual_bass
    )

    output = _run_ffmpeg(room_correction_params(stage, INPUT_FORMAT), audio, tmp_path)

    alone = _run_ffmpeg(virtual_bass_params(virtual_bass, 48000, 2), audio, tmp_path)
    assert output.shape == audio.shape
    np.testing.assert_allclose(output, alone, atol=1e-5)
