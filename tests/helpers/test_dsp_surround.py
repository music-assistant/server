"""Surround DSP channel mapping, skip rules, and tone isolation."""

from __future__ import annotations

import math
import struct
import subprocess
import wave
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.dsp import (
    AudioChannel,
    BassManagementFilter,
    ConvolutionFilter,
    DelayFilter,
    DSPConfig,
    HighLowPassFilter,
    HighLowPassMode,
    HighLowPassSlope,
    ParametricEQBand,
    ParametricEQFilter,
)
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.constants import (
    CHANNEL_ORDER_ALSA,
    CONF_CHANNEL_ORDER,
    CONF_SURROUND_OUTPUT,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.dsp import (
    ComplexFilter,
    convolution_ir_ids,
    filter_to_ffmpeg_params,
)
from music_assistant.helpers.ffmpeg import _build_filtergraph_args, get_ffmpeg_channel_args
from music_assistant.helpers.surround import FLAC_CHANNEL_NAMES, channel_order_filter

IR_DIR = "/irs"
SAMPLE_RATE = 48000
TONE_HZ = {
    "FL": 440.0,
    "FR": 550.0,
    "FC": 660.0,
    "LFE": 60.0,
    "BL": 770.0,
    "BR": 880.0,
    "SL": 990.0,
    "SR": 1110.0,
}
LAYOUTS = {
    2: ("FL", "FR"),
    4: FLAC_CHANNEL_NAMES[4],
    6: FLAC_CHANNEL_NAMES[6],
    8: FLAC_CHANNEL_NAMES[8],
}


def _format(channels: int) -> AudioFormat:
    return AudioFormat(sample_rate=SAMPLE_RATE, channels=channels)


def _write_tones(path: Path, channels: int, seconds: float = 0.2) -> None:
    names = LAYOUTS[channels]
    frames = int(SAMPLE_RATE * seconds)
    with wave.open(str(path), "w") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        packed = bytearray()
        for index in range(frames):
            time = index / SAMPLE_RATE
            for name in names:
                sample = int(0.25 * 32767 * math.sin(2 * math.pi * TONE_HZ[name] * time))
                packed += struct.pack("<h", sample)
        wav.writeframes(packed)


def _read_channels(path: Path) -> np.ndarray[Any, Any]:
    with wave.open(str(path), "r") as wav:
        channels = wav.getnchannels()
        frames = wav.getnframes()
        raw = wav.readframes(frames)
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float64)
    return data.reshape(-1, channels)


def _channel_rms(samples: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
    rms: np.ndarray[Any, Any] = np.sqrt(np.mean(np.square(samples), axis=0))
    return rms


def _apply(
    source: Path,
    dest: Path,
    params: list[str | ComplexFilter],
    extra_filters: list[str] | None = None,
    channels: int = 2,
) -> None:
    chain: list[str | ComplexFilter] = [*params, *(extra_filters or [])]
    input_args, filter_args = _build_filtergraph_args(chain)
    layout_args = get_ffmpeg_channel_args(_format(channels))
    command = [
        "ffmpeg",
        "-y",
        *layout_args,
        "-i",
        str(source),
        *input_args,
        *filter_args,
        str(dest),
    ]
    result = subprocess.run(  # noqa: S603
        command, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr[-2000:])


def _band(channel: AudioChannel, gain: float = -18.0) -> ParametricEQFilter:
    return ParametricEQFilter(
        enabled=True,
        preamp=0.0,
        per_channel_preamp={},
        bands=[
            ParametricEQBand(
                frequency=TONE_HZ[str(channel)] if channel != AudioChannel.ALL else 1000.0,
                q=1.0,
                gain=gain,
                channel=channel,
            )
        ],
    )


def test_bl_band_selects_back_left_on_51() -> None:
    """A back-left band writes :c=BL on a 5.1 stream."""
    params = filter_to_ffmpeg_params(_band(AudioChannel.BL), _format(6), ir_dir=IR_DIR, irs={})
    assert len(params) == 1
    assert isinstance(params[0], str)
    assert params[0].endswith(":c=BL")


def test_fc_band_is_skipped_on_quad() -> None:
    """4.0 has no centre, so a stored FC band emits nothing."""
    params = filter_to_ffmpeg_params(_band(AudioChannel.FC), _format(4), ir_dir=IR_DIR, irs={})
    assert params == []


def test_unknown_band_is_skipped() -> None:
    """An unused channel name is stored and not applied to every speaker."""
    dsp_filter = ParametricEQFilter(
        enabled=True,
        bands=[ParametricEQBand(channel=AudioChannel.UNKNOWN, gain=-12.0)],
    )
    assert filter_to_ffmpeg_params(dsp_filter, _format(6), ir_dir=IR_DIR, irs={}) == []


def test_lfe_preamp_keeps_the_51_layout() -> None:
    """An LFE preamp changes only the LFE expression of the 5.1 pan."""
    dsp_filter = ParametricEQFilter(
        enabled=True,
        preamp=0.0,
        per_channel_preamp={AudioChannel.LFE: -6.0},
        bands=[],
    )
    expected_gain = 10 ** (-6.0 / 20)
    params = filter_to_ffmpeg_params(dsp_filter, _format(6), ir_dir=IR_DIR, irs={})
    assert params == [f"pan=5.1|FL=FL|FR=FR|FC=FC|LFE={expected_gain}*LFE|BL=BL|BR=BR"]


def test_legacy_left_band_still_selects_fl() -> None:
    """A stored FL band still writes :c=FL on stereo."""
    params = filter_to_ffmpeg_params(_band(AudioChannel.FL), _format(2), ir_dir=IR_DIR, irs={})
    assert isinstance(params[0], str)
    assert params[0].endswith(":c=FL")


def test_centre_delay_uses_sample_counts() -> None:
    """A farther centre speaker is delayed; the nearest speakers stay at 0."""
    dsp_filter = DelayFilter(enabled=True, distances={AudioChannel.FC: 1.0})
    params = filter_to_ffmpeg_params(dsp_filter, _format(6), ir_dir=IR_DIR, irs={})
    samples = round(1.0 / 343.0 * SAMPLE_RATE)
    assert params == [f"adelay=0S|0S|{samples}S|0S|0S|0S"]


def test_quad_ignores_a_stored_centre_distance() -> None:
    """4.0 has no centre, so a stored FC distance emits no delay."""
    dsp_filter = DelayFilter(enabled=True, distances={AudioChannel.FC: 1.0})
    assert filter_to_ffmpeg_params(dsp_filter, _format(4), ir_dir=IR_DIR, irs={}) == []


def test_high_pass_can_leave_lfe_alone() -> None:
    """A high-pass aimed at FC writes :c=FC."""
    dsp_filter = HighLowPassFilter(
        enabled=True,
        mode=HighLowPassMode.HIGH_PASS,
        frequency=80.0,
        slope=HighLowPassSlope.DB12,
        channel=AudioChannel.FC,
    )
    params = filter_to_ffmpeg_params(dsp_filter, _format(6), ir_dir=IR_DIR, irs={})
    assert len(params) == 1
    assert isinstance(params[0], str)
    assert params[0].endswith(":c=FC")


def test_surround_convolution_uses_one_ir_per_speaker() -> None:
    """A 5.1 convolution with a centre IR splits, convolves FC, and joins."""
    dsp_filter = ConvolutionFilter(
        enabled=True,
        per_channel_irs={AudioChannel.FC: "abc123"},
    )
    irs = {"abc123": {"sample_rate": SAMPLE_RATE}}
    params = filter_to_ffmpeg_params(dsp_filter, _format(6), ir_dir=IR_DIR, irs=irs)
    assert len(params) == 1
    assert isinstance(params[0], ComplexFilter)
    assert "channelsplit=channel_layout=5.1" in params[0].body
    assert "afir=irnorm=1[FCf]" in params[0].body
    assert params[0].inputs[0].path == "/irs/abc123.wav"


def test_stereo_convolution_still_uses_ir_id() -> None:
    """A stereo stream keeps the existing mono-or-stereo impulse response."""
    dsp_filter = ConvolutionFilter(enabled=True, ir_id="abc123")
    params = filter_to_ffmpeg_params(dsp_filter, _format(2), ir_dir=IR_DIR, irs={})
    assert isinstance(params[0], ComplexFilter)
    assert params[0].body == "afir=irnorm=1"


def test_bass_management_is_skipped_without_lfe() -> None:
    """4.0 has no LFE, so bass management emits nothing."""
    dsp_filter = BassManagementFilter(enabled=True)
    assert filter_to_ffmpeg_params(dsp_filter, _format(4), ir_dir=IR_DIR, irs={}) == []


@pytest.mark.parametrize("channels", [4, 6, 8])
def test_channel_tone_stays_on_its_speaker(tmp_path: Path, channels: int) -> None:
    """A band on one speaker leaves the other tones on their own channels."""
    source = tmp_path / "in.wav"
    dest = tmp_path / "out.wav"
    _write_tones(source, channels)
    names = LAYOUTS[channels]
    target = AudioChannel.BL if channels >= 4 else AudioChannel.FL
    params = filter_to_ffmpeg_params(_band(target), _format(channels), ir_dir=IR_DIR, irs={})
    extra = []
    if order := channel_order_filter(channels, CHANNEL_ORDER_ALSA):
        extra.append(order)
    _apply(source, dest, params, extra, channels=channels)
    before = _channel_rms(_read_channels(source))
    after = _channel_rms(_read_channels(dest))
    target_index = names.index(str(target))
    if extra:
        # ALSA 5.1/7.1 move back left from FLAC index 4 to wire index 2.
        alsa_index = 2
        source_order = (0, 1, 4, 5, 2, 3) if channels == 6 else (0, 1, 4, 5, 2, 3, 6, 7)
        assert after[alsa_index] < before[target_index] * 0.4
        for index, level in enumerate(after):
            if index != alsa_index:
                assert level == pytest.approx(before[source_order[index]], rel=0.15)
    else:
        assert after[target_index] < before[target_index] * 0.4
        for index, level in enumerate(after):
            if index != target_index:
                assert level == pytest.approx(before[index], rel=0.15)


def test_quad_skips_a_stored_centre_band(tmp_path: Path) -> None:
    """A stored FC band on 4.0 leaves every quad tone where it started."""
    source = tmp_path / "in.wav"
    dest = tmp_path / "out.wav"
    _write_tones(source, 4)
    params = filter_to_ffmpeg_params(_band(AudioChannel.FC), _format(4), ir_dir=IR_DIR, irs={})
    assert params == []
    _apply(source, dest, params, channels=4)
    before = _channel_rms(_read_channels(source))
    after = _channel_rms(_read_channels(dest))
    np.testing.assert_allclose(after, before, rtol=0.05)


def test_lfe_preamp_lowers_only_lfe(tmp_path: Path) -> None:
    """An LFE preamp drops the subwoofer tone and leaves the other 5.1 tones."""
    source = tmp_path / "in.wav"
    dest = tmp_path / "out.wav"
    _write_tones(source, 6)
    dsp_filter = ParametricEQFilter(
        enabled=True,
        preamp=0.0,
        per_channel_preamp={AudioChannel.LFE: -12.0},
        bands=[],
    )
    params = filter_to_ffmpeg_params(dsp_filter, _format(6), ir_dir=IR_DIR, irs={})
    extra = [channel_order_filter(6, CHANNEL_ORDER_ALSA) or ""]
    _apply(source, dest, params, [item for item in extra if item], channels=6)
    before = _channel_rms(_read_channels(source))
    after = _channel_rms(_read_channels(dest))
    # ALSA wire index 5 is LFE.
    assert after[5] < before[3] * 0.4
    for wire, flac in enumerate((0, 1, 4, 5, 2, 3)):
        if wire != 5:
            assert after[wire] == pytest.approx(before[flac], rel=0.15)


def test_centre_delay_shifts_only_the_centre(tmp_path: Path) -> None:
    """A centre delay postpones the FC onset and leaves the other speakers."""
    source = tmp_path / "in.wav"
    dest = tmp_path / "out.wav"
    _write_tones(source, 6, seconds=0.3)
    dsp_filter = DelayFilter(enabled=True, distances={AudioChannel.FC: 2.0})
    params = filter_to_ffmpeg_params(dsp_filter, _format(6), ir_dir=IR_DIR, irs={})
    _apply(source, dest, params, channels=6)
    samples = _read_channels(dest)
    delay = round(2.0 / 343.0 * SAMPLE_RATE)
    centre = np.abs(samples[:, 2])
    left = np.abs(samples[:, 0])
    assert np.max(centre[: delay - 2]) < 50
    assert np.max(centre[delay : delay + 20]) > 500
    assert np.max(left[:20]) > 500


def test_bass_management_moves_low_front_energy_onto_lfe(tmp_path: Path) -> None:
    """Bass below the crossover leaves the front speakers and appears on LFE."""
    source = tmp_path / "bass.wav"
    dest = tmp_path / "out.wav"
    frames = int(SAMPLE_RATE * 0.25)
    with wave.open(str(source), "w") as wav:
        wav.setnchannels(6)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        packed = bytearray()
        for index in range(frames):
            time = index / SAMPLE_RATE
            fl = int(0.3 * 32767 * math.sin(2 * math.pi * 40.0 * time))
            packed += struct.pack("<hhhhhh", fl, 0, 0, 0, 0, 0)
        wav.writeframes(packed)
    params = filter_to_ffmpeg_params(
        BassManagementFilter(enabled=True, frequency=80.0),
        _format(6),
        ir_dir=IR_DIR,
        irs={},
    )
    extra = [channel_order_filter(6, CHANNEL_ORDER_ALSA) or ""]
    _apply(source, dest, params, [item for item in extra if item], channels=6)
    after = _channel_rms(_read_channels(dest))
    # After ALSA pan, FL is still wire 0 and LFE is wire 5.
    assert after[5] > after[0]
    assert after[5] > 500


def test_centre_convolution_changes_only_fc(tmp_path: Path) -> None:
    """A mono IR on FC convolves the centre and copies the other 5.1 channels."""
    source = tmp_path / "in.wav"
    dest = tmp_path / "out.wav"
    ir_path = tmp_path / "abc123.wav"
    _write_tones(source, 6)
    with wave.open(str(ir_path), "w") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(b"\x00\x00" * 48 + struct.pack("<h", 16000) + b"\x00\x00" * 15)
    dsp_filter = ConvolutionFilter(
        enabled=True,
        per_channel_irs={AudioChannel.FC: "abc123"},
    )
    params = filter_to_ffmpeg_params(
        dsp_filter,
        _format(6),
        ir_dir=str(tmp_path),
        irs={"abc123": {"sample_rate": SAMPLE_RATE}},
    )
    extra = [channel_order_filter(6, CHANNEL_ORDER_ALSA) or ""]
    _apply(source, dest, params, [item for item in extra if item], channels=6)
    before = _read_channels(source)
    after = _read_channels(dest)
    # ALSA wire index 4 is FC. The delayed impulse shifts that waveform by 48 samples.
    np.testing.assert_allclose(after[48:, 4], before[:-48, 2], atol=400)
    assert not np.allclose(after[:, 4], before[:, 2], atol=400)
    source_order = (0, 1, 4, 5, 2, 3)
    for wire, flac in enumerate(source_order):
        if wire != 4:
            np.testing.assert_allclose(after[:, wire], before[:, flac], atol=200)


def _surround_player() -> MagicMock:
    protocol = MagicMock()
    protocol.protocol_id = "player-1"
    protocol.output_codec = ContentType.FLAC
    wide = MagicMock()
    wide.codec = ContentType.FLAC
    wide.channels = [2, 4, 6, 8]
    protocol.playable_formats = [wide]
    protocol.player.player_id = "player-1"
    return protocol


def test_output_plan_applies_dsp_before_alsa_order() -> None:
    """A 5.1 BL band is written, then the ALSA pan reorders the processed stream."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = _surround_player()
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[_band(AudioChannel.BL)],
    )
    mass.config.get_protocol_value.side_effect = lambda _id, key, default=None: {
        CONF_CHANNEL_ORDER: CHANNEL_ORDER_ALSA,
        CONF_SURROUND_OUTPUT: "5.1",
    }.get(key, default)
    mass.config.get_dsp_irs.return_value = []
    mass.storage_path = "/storage"
    mass.room_correction.playing_profile.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    audio_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=SAMPLE_RATE,
        bit_depth=32,
        channels=6,
    )
    plan = audio.get_player_output_plan("player-1", audio_format, audio_format)
    assert isinstance(plan.filter_params[0], str)
    assert plan.filter_params[0].endswith(":c=BL")
    assert plan.filter_params[-1] == "pan=6c|c0=c0|c1=c1|c2=c4|c3=c5|c4=c2|c5=c3"


def test_output_plan_skips_centre_band_on_quad() -> None:
    """A stored FC band on a 4.0 plan emits no DSP and no ALSA pan."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = _surround_player()
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[_band(AudioChannel.FC)],
    )
    mass.config.get_protocol_value.side_effect = lambda _id, key, default=None: {
        CONF_CHANNEL_ORDER: CHANNEL_ORDER_ALSA,
        CONF_SURROUND_OUTPUT: "4.0",
    }.get(key, default)
    mass.config.get_dsp_irs.return_value = []
    mass.storage_path = "/storage"
    mass.room_correction.playing_profile.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    audio_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=SAMPLE_RATE,
        bit_depth=32,
        channels=4,
    )
    plan = audio.get_player_output_plan("player-1", audio_format, audio_format)
    assert plan.filter_params == []


def test_surround_convolution_ids_ignore_the_stereo_ir() -> None:
    """A 5.1 stream opens the centre IR and leaves a leftover stereo id unopened."""
    dsp_filter = ConvolutionFilter(
        enabled=True,
        ir_id="stereo-gone",
        per_channel_irs={
            AudioChannel.FC: "abc123",
            AudioChannel.BL: "back123",
            AudioChannel.SL: "side-gone",
        },
    )
    assert convolution_ir_ids(dsp_filter, 6) == ("abc123", "back123")
    # Four channels sit between stereo and 5.1. Quad has BL and no centre.
    assert convolution_ir_ids(dsp_filter, 4) == ("back123",)
    assert convolution_ir_ids(dsp_filter, 2) == ("stereo-gone",)


def test_output_plan_keeps_surround_convolution_when_stereo_ir_is_gone() -> None:
    """A missing stereo impulse response does not drop a stored centre IR on 5.1."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = _surround_player()
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[
            ConvolutionFilter(
                enabled=True,
                ir_id="stereo-gone",
                per_channel_irs={AudioChannel.FC: "abc123"},
            )
        ],
    )
    mass.config.get_protocol_value.side_effect = lambda _id, key, default=None: {
        CONF_CHANNEL_ORDER: CHANNEL_ORDER_ALSA,
        CONF_SURROUND_OUTPUT: "5.1",
    }.get(key, default)
    mass.config.get_dsp_irs.return_value = [{"ir_id": "abc123", "sample_rate": SAMPLE_RATE}]
    mass.storage_path = "/storage"
    mass.room_correction.playing_profile.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    audio_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=SAMPLE_RATE,
        bit_depth=32,
        channels=6,
    )
    plan = audio.get_player_output_plan("player-1", audio_format, audio_format)
    assert any(
        isinstance(param, ComplexFilter) and "afir=irnorm=1[FCf]" in param.body
        for param in plan.filter_params
    )


def test_output_plan_keeps_stereo_convolution_when_a_surround_ir_is_gone() -> None:
    """A missing centre impulse response does not drop the stereo ir_id on a stereo stream."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[
            ConvolutionFilter(
                enabled=True,
                ir_id="abc123",
                per_channel_irs={AudioChannel.FC: "centre-gone"},
            )
        ],
    )
    mass.config.get_protocol_value.side_effect = lambda _id, _key, default=None: default
    mass.config.get_dsp_irs.return_value = [{"ir_id": "abc123", "sample_rate": SAMPLE_RATE}]
    mass.storage_path = "/storage"
    mass.room_correction.playing_profile.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    audio_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=SAMPLE_RATE,
        bit_depth=32,
        channels=2,
    )
    plan = audio.get_player_output_plan("player-1", audio_format, audio_format)
    assert any(
        isinstance(param, ComplexFilter) and param.body == "afir=irnorm=1"
        for param in plan.filter_params
    )


def test_output_plan_skips_bass_management_when_the_set_splits_bass() -> None:
    """A combined set that already splits bass does not also run player bass management."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[BassManagementFilter(enabled=True)],
    )
    mass.config.get_protocol_value.side_effect = lambda _id, _key, default=None: default
    mass.config.get_dsp_irs.return_value = []
    mass.room_correction.playing_profile.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    audio_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=SAMPLE_RATE,
        bit_depth=32,
        channels=6,
    )
    plan = audio.get_player_output_plan(
        "player-1",
        audio_format,
        audio_format,
        with_subwoofer=True,
    )
    assert not any(
        isinstance(param, ComplexFilter) and "asplit=2[bmm]" in param.body
        for param in plan.filter_params
    )
