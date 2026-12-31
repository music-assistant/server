"""Tests for the ffmpeg helper module."""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import subprocess
import wave
from array import array
from collections.abc import AsyncGenerator, Sequence
from math import sqrt
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from music_assistant_models.dsp import ConvolutionFilter
from music_assistant_models.enums import ContentType, SpatialFormat
from music_assistant_models.errors import AudioError
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import MASS_USER_AGENT, VERBOSE_LOG_LEVEL
from music_assistant.helpers import ffmpeg as ffmpeg_helper
from music_assistant.helpers.audio import (
    build_concat_filelist,
    create_streaming_wave_header,
    decoded_pcm_format,
    get_bit_rate,
)
from music_assistant.helpers.dsp import (
    ComplexFilter,
    ComplexFilterInput,
    filter_to_ffmpeg_params,
)
from music_assistant.helpers.ffmpeg import (
    _INPUT_READ_ARGS,
    _URL_INPUT_READ_ARGS,
    CACHE_ATTR_FFMPEG_VERSION,
    FFMpeg,
    FFMpegStreamInfo,
    LiveOverlay,
    _build_filtergraph_args,
    _build_overlay_mixer,
    _get_overlay_volume_filter,
    _parse_ffprobe_stream_info,
    apply_stream_info,
    check_ffmpeg_version,
    get_ffmpeg_args,
    get_ffmpeg_overlay_stream,
    get_ffmpeg_stream,
    mask_ffmpeg_log,
    parse_ffmpeg_duration,
    parse_ffmpeg_stream_info,
    probe_audio_stream,
    seeks_by_byte_offset,
    spatial_format_from_profile,
)
from music_assistant.helpers.process import AsyncProcess
from music_assistant.models.media_capabilities import AudioSourceRefusedError
from music_assistant.models.music_provider import ProviderStreamLimitError


def test_get_ffmpeg_args_does_not_mutate_filters() -> None:
    """Automatic resampling must not alter a caller-owned filter plan."""
    input_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=96000,
        bit_depth=32,
        channels=2,
    )
    output_format = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=16,
        channels=2,
    )
    filter_params = ["volume=-1dB"]

    get_ffmpeg_args(input_format, output_format, filter_params)

    assert filter_params == ["volume=-1dB"]


def test_get_ffmpeg_args_downmixes_multichannel_for_single_channel_output() -> None:
    """A surround source is folded to stereo before the output is narrowed to one channel."""
    input_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=48000,
        bit_depth=32,
        channels=6,
    )
    output_format = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=16,
        channels=1,
    )

    args = get_ffmpeg_args(input_format, output_format, ["pan=mono|c0=0.5*FL+0.5*FR"])

    filter_graph = args[args.index("-af") + 1]
    assert filter_graph.index("aresample=ochl=stereo:rematrix_maxval=1") < filter_graph.index(
        "pan=mono|c0=0.5*FL+0.5*FR"
    )


_PCM_OUT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
)


def _input_fflags(args: list[str]) -> list[str]:
    """Return the values of every -fflags option given to the main input."""
    input_args = args[: args.index("-i")]
    return [input_args[i + 1] for i, arg in enumerate(input_args) if arg == "-fflags"]


@pytest.mark.parametrize("content_type", [ContentType.MP3, ContentType.MPEG])
def test_get_ffmpeg_args_fastseeks_http_mp3_seek(content_type: ContentType) -> None:
    """A seek into an http mp3 byte-seeks instead of parsing every frame before the target."""
    args = get_ffmpeg_args(
        AudioFormat(content_type=content_type),
        _PCM_OUT,
        [],
        input_path="https://example.invalid/book.mp3",
        extra_input_args=["-ss", "27553"],
    )

    assert _input_fflags(args) == ["+fastseek"]


def test_get_ffmpeg_args_fastseek_keeps_provider_fflags() -> None:
    """Fastseek joins the provider's -fflags, since ffmpeg only honours the last one per input."""
    args = get_ffmpeg_args(
        AudioFormat(content_type=ContentType.MP3),
        _PCM_OUT,
        [],
        input_path="https://example.invalid/book.mp3",
        extra_input_args=["-fflags", "genpts", "-fflags", "nobuffer", "-ss", "27553"],
    )

    assert _input_fflags(args) == ["genpts", "nobuffer+fastseek"]


def test_get_ffmpeg_args_fastseek_not_added_twice() -> None:
    """Input args that already ask for fastseek keep a single +fastseek."""
    args = get_ffmpeg_args(
        AudioFormat(content_type=ContentType.MP3),
        _PCM_OUT,
        [],
        input_path="https://example.invalid/book.mp3",
        extra_input_args=["-fflags", "+fastseek", "-ss", "27553"],
    )

    assert _input_fflags(args) == ["+fastseek"]


@pytest.mark.parametrize(
    ("content_type", "input_path", "extra_input_args"),
    [
        (ContentType.MP3, "https://example.invalid/book.mp3", []),
        (ContentType.FLAC, "https://example.invalid/track.flac", ["-ss", "30"]),
        (ContentType.MP3, "/media/book.mp3", ["-ss", "30"]),
    ],
)
def test_get_ffmpeg_args_no_fastseek_outside_http_mp3_seek(
    content_type: ContentType, input_path: str, extra_input_args: list[str]
) -> None:
    """Sources other than a seeked http mp3 keep ffmpeg's accurate seek."""
    args = get_ffmpeg_args(
        AudioFormat(content_type=content_type),
        _PCM_OUT,
        [],
        input_path=input_path,
        extra_input_args=extra_input_args,
    )

    assert _input_fflags(args) == []


@pytest.mark.parametrize(
    ("content_type", "input_path", "extra_input_args", "by_byte_offset"),
    [
        (ContentType.MP3, "https://example.invalid/book.mp3", ["-ss", "30"], True),
        (ContentType.MPEG, "https://example.invalid/book.mp3", ["-ss", "30"], True),
        # fastseek asked for by the caller or the MP3 probe, whatever the format says
        (ContentType.UNKNOWN, "-", ["-fflags", "+fastseek", "-ss", "30"], True),
        (ContentType.MP3, "https://example.invalid/book.mp3", [], False),
        (ContentType.FLAC, "https://example.invalid/track.flac", ["-ss", "30"], False),
        (ContentType.MP3, "/media/book.mp3", ["-ss", "30"], False),
        (ContentType.MP3, "https://example.invalid/book.mp3", ["-f", "mp3", "-ss", "30"], False),
    ],
)
def test_seeks_by_byte_offset(
    content_type: ContentType,
    input_path: str,
    extra_input_args: list[str],
    by_byte_offset: bool,
) -> None:
    """Only a seek that ffmpeg takes by byte offset lands off the requested position."""
    assert (
        seeks_by_byte_offset(input_path, AudioFormat(content_type=content_type), extra_input_args)
        is by_byte_offset
    )


def _split_at_input(args: list[str]) -> tuple[list[str], list[str]]:
    """Split generated ffmpeg args into the part describing the input and the output."""
    idx = args.index("-i")
    return args[:idx], args[idx + 2 :]


@pytest.mark.parametrize(
    ("channels", "expected_layout"),
    [(1, "mono"), (2, "stereo")],
)
def test_get_ffmpeg_args_names_layout_up_to_stereo(channels: int, expected_layout: str) -> None:
    """Mono and stereo PCM are described by both their channel count and their layout."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_S24LE,
        sample_rate=48000,
        bit_depth=24,
        channels=channels,
    )

    input_args, output_args = _split_at_input(get_ffmpeg_args(fmt, fmt, []))

    for part in (input_args, output_args):
        assert part[part.index("-ac") + 1] == str(channels)
        assert part[part.index("-channel_layout") + 1] == expected_layout


def test_get_ffmpeg_args_omits_layout_above_stereo() -> None:
    """Surround PCM is described by its channel count alone, never as a stereo layout."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_S24LE,
        sample_rate=48000,
        bit_depth=24,
        channels=6,
    )

    input_args, output_args = _split_at_input(get_ffmpeg_args(fmt, fmt, []))

    for part in (input_args, output_args):
        assert part[part.index("-ac") + 1] == "6"
        assert "-channel_layout" not in part


def _has_tls_verify_off(input_args: list[str]) -> bool:
    """Return whether the input args disable TLS verification."""
    return any(input_args[i : i + 2] == ["-tls_verify", "0"] for i in range(len(input_args)))


@pytest.mark.parametrize(
    ("input_path", "verify_ssl", "expected"),
    [
        ("https://192.168.1.10:8123/x.mp3", False, True),
        ("https://192.168.1.10:8123/x.mp3", True, False),
        ("http://192.168.1.10/x.mp3", False, False),
    ],
)
def test_get_ffmpeg_args_skips_tls_verify_on_request(
    input_path: str, verify_ssl: bool, expected: bool
) -> None:
    """Only https inputs opened with verify_ssl off skip certificate verification."""
    args = get_ffmpeg_args(
        AudioFormat(content_type=ContentType.MP3),
        _PCM_OUT,
        [],
        input_path=input_path,
        verify_ssl=verify_ssl,
    )

    input_args, _ = _split_at_input(args)
    assert _has_tls_verify_off(input_args) is expected


def _user_agents(args: list[str]) -> list[str]:
    """Return the values of every -user_agent option in the args."""
    return [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "-user_agent"]


@pytest.mark.parametrize(
    ("input_path", "extra_input_args", "expected"),
    [
        ("https://host/a.mp3", [], [MASS_USER_AGENT]),
        ("http://host/a.mp3", ["-headers", "Cookie: a=b\r\n"], [MASS_USER_AGENT]),
        ("https://host/a.mp3", ["-user_agent", "Caller/1.0"], ["Caller/1.0"]),
        ("https://host/a.mp3", ["-headers", "user-agent: Caller/1.0\r\n"], []),
        ("/music/a.mp3", [], []),
        ("-", [], []),
    ],
    ids=["https", "http-other-headers", "caller-option", "caller-header", "local-file", "pipe"],
)
def test_get_ffmpeg_args_identifies_to_http_inputs(
    input_path: str, extra_input_args: list[str], expected: list[str]
) -> None:
    """An http input gets our user agent, unless the caller already sets one."""
    args = get_ffmpeg_args(
        AudioFormat(content_type=ContentType.MP3),
        _PCM_OUT,
        [],
        input_path=input_path,
        extra_input_args=extra_input_args,
    )

    input_args, _ = _split_at_input(args)
    assert _user_agents(input_args) == expected


def test_multichannel_pcm_folds_down_without_stretching(tmp_path: Path) -> None:
    """Raw surround PCM keeps its real width and length, and its rear channels survive."""
    source = tmp_path / "surround.pcm"
    out = tmp_path / "out.flac"
    # only the rear channels carry a tone: a downmix that drops them yields silence
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=1:sample_rate=48000",
            "-af",
            "pan=5.1|BL=c0|BR=c0",
            "-f",
            "s16le",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        sample_rate=48000,
        bit_depth=16,
        channels=6,
    )
    output_format = AudioFormat(
        content_type=ContentType.FLAC,
        sample_rate=48000,
        bit_depth=16,
        channels=2,
    )
    args = get_ffmpeg_args(
        pcm_format, output_format, [], input_path=str(source), output_path=str(out)
    )

    result = subprocess.run([*args, "-y"], capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == 0, result.stderr

    duration = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert float(duration) == pytest.approx(1.0, abs=0.05)
    assert _rms_db(out) > -40


_FOLD_RATE = 48000
_FORMAT_FOLD = "aformat=channel_layouts=stereo"
_STEREO_OUTPUTS = {
    ContentType.PCM_S16LE: 16,
    ContentType.PCM_S32LE: 32,
    ContentType.PCM_F32LE: 32,
}


def _tone_pcm(channels: int) -> tuple[list[int], bytes]:
    """
    Return the tone of each channel and one second of s16 PCM with that tone per channel.

    Every tone completes a whole number of cycles, so each sits in one bin of the spectrum.

    :param channels: Channel count of the PCM.
    """
    freqs = [300 + 100 * channel for channel in range(channels)]
    t = np.arange(_FOLD_RATE) / _FOLD_RATE
    tones = np.stack([0.5 * np.sin(2 * np.pi * freq * t) for freq in freqs], axis=1)
    return freqs, np.rint(tones * 32767).astype("<i2").tobytes()


def _decode_stereo(pcm: bytes, content_type: ContentType) -> np.ndarray:
    """Return PCM of two channels as float frames scaled to full scale."""
    dtype, full_scale = {
        ContentType.PCM_S16LE: ("<i2", 2**15),
        ContentType.PCM_S32LE: ("<i4", 2**31),
        ContentType.PCM_F32LE: ("<f4", 1),
    }[content_type]
    return np.frombuffer(pcm, dtype=dtype).astype(np.float64).reshape(-1, 2) / full_scale


def _tone_levels_db(frames: np.ndarray, freqs: Sequence[int], rate: int) -> np.ndarray:
    """
    Return the level in dB of each tone on each channel of the frames.

    :param frames: Float frames, one column per channel.
    :param freqs: The tones to measure.
    :param rate: Sample rate of the frames.
    """
    window = np.hanning(len(frames))
    spectrum = np.abs(np.fft.rfft(frames * window[:, None], axis=0)) * 2 / window.sum()
    bins = np.rint(np.asarray(freqs) * len(frames) / rate).astype(int)
    levels: np.ndarray = 20 * np.log10(np.maximum(spectrum[bins], 1e-12))
    return levels


def _fold_to_stereo(channels: int, content_type: ContentType) -> tuple[list[int], bytes]:
    """
    Run multi-channel s16 tones through the command get_ffmpeg_args builds for a stereo output.

    :param channels: Channel count of the source.
    :param content_type: PCM format of the stereo output.
    """
    freqs, source = _tone_pcm(channels)
    input_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=_FOLD_RATE, bit_depth=16, channels=channels
    )
    output_format = AudioFormat(
        content_type=content_type,
        sample_rate=_FOLD_RATE,
        bit_depth=_STEREO_OUTPUTS[content_type],
        channels=2,
    )
    args = get_ffmpeg_args(input_format, output_format, [])
    return freqs, subprocess.run(args, input=source, capture_output=True, check=True).stdout  # noqa: S603


@pytest.mark.parametrize("channels", [6, 8])
def test_fold_to_stereo_has_one_level_in_every_format(channels: int) -> None:
    """A 5.1 or 7.1 source folded to stereo comes out at the same level in s16, s32 and f32."""
    levels = {}
    for content_type in _STEREO_OUTPUTS:
        freqs, pcm = _fold_to_stereo(channels, content_type)
        levels[content_type] = _tone_levels_db(_decode_stereo(pcm, content_type), freqs, _FOLD_RATE)
    reference = levels[ContentType.PCM_S16LE]
    # the front left tone reaches the left channel: the fold is not silent
    assert reference[0, 0] > -20
    audible = reference > -100
    for content_type, measured in levels.items():
        np.testing.assert_allclose(
            measured[audible],
            reference[audible],
            atol=0.01,
            err_msg=f"{content_type} differs from s16 in dB",
        )


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize("content_type", [ContentType.PCM_S16LE, ContentType.PCM_S32LE])
def test_fold_to_stereo_keeps_the_integer_output_of_the_format_fold(
    monkeypatch: pytest.MonkeyPatch, channels: int, content_type: ContentType
) -> None:
    """Into an integer format the fold gives the same bytes as FFmpeg's default stereo fold."""
    _, folded = _fold_to_stereo(channels, content_type)
    monkeypatch.setattr(ffmpeg_helper, "_get_channel_conform_filter", lambda *_: _FORMAT_FOLD)
    _, format_folded = _fold_to_stereo(channels, content_type)

    assert folded == format_folded


@pytest.mark.parametrize("channels", [1, 2])
def test_mono_and_stereo_reach_a_stereo_output_unchanged(channels: int) -> None:
    """Stereo passes without a channel filter; mono is duplicated at its own level."""
    _, source = _tone_pcm(channels)
    input_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=_FOLD_RATE, bit_depth=16, channels=channels
    )
    output_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=_FOLD_RATE, bit_depth=16, channels=2
    )
    args = get_ffmpeg_args(input_format, output_format, [])
    output = subprocess.run(args, input=source, capture_output=True, check=True).stdout  # noqa: S603

    if channels == 2:
        assert "-af" not in args
        assert output == source
    else:
        assert args[args.index("-af") + 1] == "pan=stereo|c0=c0|c1=c0"
        samples = array("h", source)
        assert output == bytes(array("h", [sample for sample in samples for _ in range(2)]))


def _write_dsf(path: Path, freqs: Sequence[int], blocks: int = 43) -> None:
    """
    Write a 5.1 DSF file with a tone per channel; a frequency of 0 leaves a channel silent.

    :param path: File to write.
    :param freqs: The tone of each channel, in DSF order (FL, FR, C, LFE, BL, BR).
    :param blocks: Length in blocks of 4096 bytes per channel.
    """
    dsd_rate, block_size = 2822400, 4096
    bits = block_size * 8 * blocks
    t = np.arange(bits) / dsd_rate
    channels = []
    for freq in freqs:
        signal = 0.5 * np.sin(2 * np.pi * freq * t) if freq else np.zeros(bits)
        # a first order sigma-delta modulator: a one wherever the running sum of the
        # signal (as a density from 0 to 1) passes the next integer
        density = np.floor(np.cumsum((signal + 1) / 2))
        stream = np.diff(density, prepend=0).astype(np.uint8)
        channels.append(np.packbits(stream, bitorder="little").reshape(-1, block_size))
    data = np.stack(channels, axis=1).tobytes()
    data_chunk = b"data" + struct.pack("<Q", 12 + len(data)) + data
    # format version 1, DSD raw, channel type 7 (5.1), 1 bit LSB first, no reserved bits
    fmt_chunk = b"fmt " + struct.pack(
        "<QIIIIIIQII", 52, 1, 0, 7, len(freqs), dsd_rate, 1, bits, block_size, 0
    )
    size = 28 + len(fmt_chunk) + len(data_chunk)
    path.write_bytes(b"DSD " + struct.pack("<QQQ", 28, size, 0) + fmt_chunk + data_chunk)


def test_multichannel_dsd_folds_to_the_integer_level(tmp_path: Path) -> None:
    """A 5.1 DSD file decoded to the float PCM a buffer holds has the level of a 16-bit fold."""
    dsf = tmp_path / "surround.dsf"
    freqs = [1000, 1500, 2000, 0, 2500, 3000]
    _write_dsf(dsf, freqs)
    streamdetails = StreamDetails(
        provider="test",
        item_id="1",
        audio_format=AudioFormat(
            content_type=ContentType.DSF,
            codec_type=ContentType.DSD_LSBF_PLANAR,
            sample_rate=352800,
            bit_depth=8,
            channels=6,
        ),
        path=str(dsf),
    )
    buffer_format = decoded_pcm_format(streamdetails)
    assert buffer_format.content_type == ContentType.PCM_F32LE
    assert buffer_format.channels == 2
    integer_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        sample_rate=buffer_format.sample_rate,
        bit_depth=16,
        channels=2,
    )
    tones = [freq for freq in freqs if freq]
    levels = []
    for output_format in (buffer_format, integer_format):
        args = get_ffmpeg_args(streamdetails.audio_format, output_format, [], input_path=str(dsf))
        pcm = subprocess.run(args, capture_output=True, check=True).stdout  # noqa: S603
        frames = _decode_stereo(pcm, output_format.content_type)
        # leave out the start, where the decoder's filters settle
        levels.append(_tone_levels_db(frames[len(frames) // 4 :], tones, output_format.sample_rate))
    buffer_levels, integer_levels = levels
    audible = integer_levels > -60
    # every tone reaches a stereo channel: the fold drops no channel
    assert audible.any(axis=1).all()
    np.testing.assert_allclose(
        buffer_levels[audible],
        integer_levels[audible],
        atol=0.05,
        err_msg="the float decode differs from the 16-bit fold in dB",
    )


def _output_args(args: list[str]) -> list[str]:
    """Return the output section of an ffmpeg command line (everything past the input path)."""
    return args[args.index("-i") + 2 :]


def test_flac_keeps_its_block_size_at_a_high_sample_rate() -> None:
    """The pin is on the sample count, so a 96kHz stream is not left on ffmpeg's 2304."""
    args = _output_args(
        get_ffmpeg_args(
            input_format=AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=96000),
            output_format=AudioFormat(content_type=ContentType.FLAC, sample_rate=96000),
            filter_params=[],
        )
    )

    assert args[args.index("-frame_size") + 1] == "4096"


def test_flac_output_uses_the_block_size_real_files_carry() -> None:
    """
    FLAC output is pinned to a 4096 sample block, whatever the sample rate.

    Compression level 0, which we use for encoding speed, otherwise sizes the block by
    time: 1152 samples at 44.1kHz. That is three and a half times as many frame headers
    and CRCs for the same audio, which costs on both the encode and the decode.
    """
    args = _output_args(
        get_ffmpeg_args(
            input_format=AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100),
            output_format=AudioFormat(content_type=ContentType.FLAC, sample_rate=44100),
            filter_params=[],
        )
    )

    assert args[args.index("-frame_size") + 1] == "4096"


@pytest.mark.parametrize(
    ("content_type", "encoder_args"),
    [
        (ContentType.AAC, ["-f", "adts", "-c:a", "aac", "-b:a", "256k"]),
        (ContentType.MP3, ["-f", "mp3", "-b:a", "320k"]),
        (ContentType.WAV, ["-ar", "44100", "-acodec", "pcm_s16le", "-f", "wav"]),
        (
            ContentType.FLAC,
            [
                "-sample_fmt",
                "s16",
                "-ar",
                "44100",
                "-f",
                "flac",
                "-compression_level",
                "0",
                "-frame_size",
                "4096",
            ],
        ),
    ],
)
def test_get_ffmpeg_args_encoded_output_declares_channels(
    content_type: ContentType, encoder_args: list[str]
) -> None:
    """Every encoded output format is handed the requested channel count."""
    input_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
    )
    output_format = AudioFormat(content_type=content_type, sample_rate=44100, bit_depth=16)

    args = get_ffmpeg_args(input_format, output_format, [])

    assert _output_args(args) == ["-ac", "2", "-channel_layout", "stereo", *encoder_args, "-"]


@pytest.mark.parametrize("content_type", [ContentType.MP3, ContentType.AAC])
def test_a_lossy_encode_gets_the_bit_rate_of_its_format(content_type: ContentType) -> None:
    """A format names its bit rate, and the one estimated for it is the one it has by default."""

    def bit_rate_arg(bit_rate: int | None) -> str:
        output_format = AudioFormat(content_type=content_type, bit_rate=bit_rate)
        args = get_ffmpeg_args(
            AudioFormat(content_type=ContentType.PCM_S16LE), output_format, filter_params=[]
        )
        return args[args.index("-b:a") + 1]

    assert bit_rate_arg(96) == "96k"
    assert bit_rate_arg(get_bit_rate(AudioFormat(content_type=content_type))) == bit_rate_arg(None)


def test_dolby_digital_plus_output_carries_its_bit_rate_and_dialogue_level() -> None:
    """A 5.1 stream in Dolby Digital Plus is marked with a dialogue level of -20 dB."""
    input_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=6
    )
    output_format = AudioFormat(
        content_type=ContentType.MP4,
        codec_type=ContentType.EAC3,
        sample_rate=48000,
        bit_depth=16,
        channels=6,
    )

    args = _output_args(get_ffmpeg_args(input_format, output_format, []))

    assert args[args.index("-c:a") :][:6] == ["-c:a", "eac3", "-b:a", "1024k", "-dialnorm", "-20"]


def test_get_ffmpeg_args_single_channel_output_declares_mono() -> None:
    """A one channel target is declared as mono rather than stereo."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=1
    )
    output_format = AudioFormat(
        content_type=ContentType.WAV, sample_rate=44100, bit_depth=16, channels=1
    )

    args = get_ffmpeg_args(fmt, output_format, [])

    assert _output_args(args) == [
        "-ac",
        "1",
        "-channel_layout",
        "mono",
        "-ar",
        "44100",
        "-acodec",
        "pcm_s16le",
        "-f",
        "wav",
        "-",
    ]


def test_get_ffmpeg_args_pcm_input_ignores_stale_source_codec() -> None:
    """A PCM input keeps its raw decoder even when a source codec is still attached."""
    # background analysis builds its PCM format from the track's own AudioFormat,
    # which swaps content_type but carries the encoded codec_type over
    input_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        codec_type=ContentType.FLAC,
        sample_rate=96000,
        bit_depth=16,
        channels=2,
    )

    args = get_ffmpeg_args(input_format, input_format, [], input_path="-", output_path="NULL")
    input_args = args[: args.index("-i")]

    assert input_args.count("-acodec") == 1
    assert input_args[input_args.index("-acodec") + 1] == "pcm_s16le"
    assert "flac" not in input_args


def test_get_ffmpeg_args_encoded_input_still_declares_source_codec() -> None:
    """A non-PCM input keeps declaring the codec ffmpeg should decode with."""
    input_format = AudioFormat(
        content_type=ContentType.FLAC,
        codec_type=ContentType.FLAC,
        sample_rate=96000,
        bit_depth=16,
        channels=2,
    )
    output_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=96000, bit_depth=16, channels=2
    )

    args = get_ffmpeg_args(input_format, output_format, [], input_path="-")
    input_args = args[: args.index("-i")]

    assert input_args.count("-acodec") == 1
    assert input_args[input_args.index("-acodec") + 1] == "flac"


@pytest.mark.parametrize(
    ("output_path", "output_content_type", "expected"),
    [
        ("NULL", ContentType.FLAC, ["-f", "null", "-"]),
        ("-", ContentType.NUT, ["-vn", "-dn", "-sn", "-acodec", "copy", "-f", "nut", "-"]),
    ],
)
def test_get_ffmpeg_args_passthrough_sinks_omit_channels(
    output_path: str, output_content_type: ContentType, expected: list[str]
) -> None:
    """The analysis sink and the cache passthrough declare no channel count of their own."""
    input_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=1
    )
    output_format = AudioFormat(
        content_type=output_content_type, sample_rate=44100, bit_depth=16, channels=1
    )

    args = get_ffmpeg_args(input_format, output_format, [], output_path=output_path)

    assert _output_args(args) == expected


def test_get_ffmpeg_args_duplicates_mono_source_for_stereo_output() -> None:
    """A mono source is widened by duplication, ahead of the caller's own filters."""
    input_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=1
    )
    output_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=2
    )

    args = get_ffmpeg_args(input_format, output_format, ["volume=-1dB"])

    assert args[args.index("-af") + 1] == "pan=stereo|c0=c0|c1=c0,volume=-1dB"


def test_get_ffmpeg_args_mono_source_to_mono_output_is_not_widened() -> None:
    """A mono source kept at one channel needs no channel filter at all."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=1
    )
    output_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=1
    )

    args = get_ffmpeg_args(fmt, output_format, [])

    assert "-af" not in args


# -- parse_ffmpeg_stream_info --


def test_parse_stream_info_mp3() -> None:
    """Lossy MP3 line yields codec/sample rate/bit rate, but no bit depth."""
    line = "Stream #0:0: Audio: mp3, 44100 Hz, stereo, fltp, 320 kb/s"
    info = parse_ffmpeg_stream_info(line)
    assert info == FFMpegStreamInfo(
        codec=ContentType.MP3,
        sample_rate=44100,
        bit_depth=None,
        bit_rate=320,
    )


def test_parse_stream_info_aac_with_profile_and_language() -> None:
    """AAC line with profile annotation and language tag is parsed correctly."""
    line = "Stream #0:0(eng): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 254 kb/s"
    info = parse_ffmpeg_stream_info(line)
    assert info is not None
    assert info.codec == ContentType.AAC
    assert info.sample_rate == 44100
    assert info.bit_rate == 254
    assert info.bit_depth is None


def test_parse_stream_info_flac_16bit() -> None:
    """16-bit FLAC: bit depth is inferred from the s16 sample format token."""
    line = "Stream #0:0: Audio: flac, 44100 Hz, stereo, s16, 1024 kb/s"
    info = parse_ffmpeg_stream_info(line)
    assert info == FFMpegStreamInfo(
        codec=ContentType.FLAC,
        sample_rate=44100,
        bit_depth=16,
        bit_rate=1024,
    )


def test_parse_stream_info_flac_24bit_in_s32() -> None:
    """24-bit FLAC is stored in s32; the explicit "(24 bit)" annotation wins."""
    line = "Stream #0:0: Audio: flac, 96000 Hz, stereo, s32 (24 bit)"
    info = parse_ffmpeg_stream_info(line)
    assert info == FFMpegStreamInfo(
        codec=ContentType.FLAC,
        sample_rate=96000,
        bit_depth=24,
        bit_rate=None,
    )


def test_parse_stream_info_flac_24bit_hires_with_bitrate() -> None:
    """High-resolution 24-bit FLAC at 192k with reported bit rate."""
    line = "Stream #0:0: Audio: flac, 192000 Hz, stereo, s32 (24 bit), 5644 kb/s"
    info = parse_ffmpeg_stream_info(line)
    assert info == FFMpegStreamInfo(
        codec=ContentType.FLAC,
        sample_rate=192000,
        bit_depth=24,
        bit_rate=5644,
    )


def test_parse_stream_info_pcm_s16le() -> None:
    """PCM stream reports codec via try_parse, sample format gives bit depth."""
    line = "Stream #0:0: Audio: pcm_s16le, 44100 Hz, stereo, s16, 1411 kb/s"
    info = parse_ffmpeg_stream_info(line)
    assert info == FFMpegStreamInfo(
        codec=ContentType.PCM_S16LE,
        sample_rate=44100,
        bit_depth=16,
        bit_rate=1411,
    )


def test_parse_stream_info_opus_without_bitrate() -> None:
    """Opus often omits bit rate; we still get codec and sample rate."""
    line = "Stream #0:0: Audio: opus, 48000 Hz, stereo, fltp"
    info = parse_ffmpeg_stream_info(line)
    assert info == FFMpegStreamInfo(
        codec=ContentType.OPUS,
        sample_rate=48000,
        bit_depth=None,
        bit_rate=None,
    )


def test_parse_stream_info_alac_planar() -> None:
    """ALAC reported with s16p (planar) sample format still yields 16-bit depth."""
    line = "Stream #0:0: Audio: alac (alac / 0x63616C61), 44100 Hz, stereo, s16p"
    info = parse_ffmpeg_stream_info(line)
    assert info is not None
    assert info.codec == ContentType.ALAC
    assert info.sample_rate == 44100
    assert info.bit_depth == 16


def test_parse_stream_info_returns_none_for_non_stream_line() -> None:
    """Non-stream log lines must return None."""
    assert parse_ffmpeg_stream_info("Duration: 00:03:25.78, start: 0.000000") is None
    assert parse_ffmpeg_stream_info("[error] Invalid data found") is None
    assert parse_ffmpeg_stream_info("") is None


def test_parse_stream_info_ignores_video_stream() -> None:
    """Video stream lines must not be misparsed as audio."""
    line = "Stream #0:0: Video: h264 (High), yuv420p, 1920x1080, 5000 kb/s, 25 fps"
    assert parse_ffmpeg_stream_info(line) is None


def test_parse_stream_info_unknown_codec_still_yields_other_fields() -> None:
    """Unrecognised codec token returns UNKNOWN but sample rate / bit rate are still parsed."""
    line = "Stream #0:0: Audio: somenewcodec, 48000 Hz, stereo, 192 kb/s"
    info = parse_ffmpeg_stream_info(line)
    assert info is not None
    assert info.codec == ContentType.UNKNOWN
    assert info.sample_rate == 48000
    assert info.bit_rate == 192
    assert info.bit_depth is None


# -- parse_ffmpeg_duration --


def test_parse_duration_typical() -> None:
    """Typical 'Duration: HH:MM:SS.ms' line yields total seconds, with their fraction."""
    line = "Duration: 00:03:25.78, start: 0.000000, bitrate: 320 kb/s"
    assert parse_ffmpeg_duration(line) == pytest.approx(3 * 60 + 25.78)


def test_parse_duration_one_hour() -> None:
    """Hours component is honoured."""
    assert parse_ffmpeg_duration("Duration: 01:00:00.00, bitrate: 128 kb/s") == 3600


def test_parse_duration_under_one_second() -> None:
    """Sub-second durations keep their fraction."""
    assert parse_ffmpeg_duration("Duration: 00:00:00.50, bitrate: 128 kb/s") == 0.5


def test_parse_duration_whole_seconds() -> None:
    """A duration without a fraction is a whole number."""
    duration = parse_ffmpeg_duration("Duration: 00:03:35.00, start: 0.000000, bitrate: N/A")
    assert duration == 215
    assert duration is not None
    assert duration.is_integer()


def test_parse_duration_na_returns_none() -> None:
    """Live streams report 'Duration: N/A' — must not match."""
    assert parse_ffmpeg_duration("Duration: N/A, start: 0.000000, bitrate: N/A") is None


def test_parse_duration_unrelated_line_returns_none() -> None:
    """Random log lines must return None."""
    assert parse_ffmpeg_duration("Stream #0:0: Audio: mp3, 44100 Hz") is None
    assert parse_ffmpeg_duration("") is None


# -- get_ffmpeg_overlay_stream (end-to-end with a real ffmpeg process) --

_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=2
)
_BYTES_PER_SECOND = _PCM_FORMAT.pcm_sample_size  # 1 second of PCM audio


@pytest.fixture
def overlay_file(tmp_path: Path) -> Path:
    """Generate a 1 second mono sine-tone wav file to use as overlay source."""
    overlay_path = tmp_path / "overlay.wav"
    subprocess.run(  # noqa: S603
        ["ffmpeg", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(overlay_path)],  # noqa: S607
        check=True,
        capture_output=True,
    )
    return overlay_path


@pytest.fixture
def overlay_file_stereo(tmp_path: Path) -> Path:
    """Generate a stereo overlay wav carrying the same tone as ``overlay_file`` on both channels."""
    overlay_path = tmp_path / "overlay_stereo.wav"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-af",
            "pan=stereo|c0=c0|c1=c0",
            str(overlay_path),
        ],
        check=True,
        capture_output=True,
    )
    return overlay_path


@pytest.fixture
def overlay_file_wide_stereo(tmp_path: Path) -> Path:
    """Generate a 1 second stereo overlay wav with the tone on the left channel only."""
    overlay_path = tmp_path / "overlay_wide.wav"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-af",
            "pan=stereo|c0=c0",
            str(overlay_path),
        ],
        check=True,
        capture_output=True,
    )
    return overlay_path


@pytest.fixture
def overlay_file_with_silent_intro(tmp_path: Path) -> Path:
    """Generate a 2 second overlay wav that starts with 1s of silence then a 1s tone."""
    overlay_path = tmp_path / "overlay_silent_intro.wav"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-af",
            "adelay=1000:all=1",
            str(overlay_path),
        ],
        check=True,
        capture_output=True,
    )
    return overlay_path


async def _silence(seconds: int) -> AsyncGenerator[bytes]:
    """Yield the given amount of seconds of PCM silence in 1-second chunks."""
    for _ in range(seconds):
        yield b"\x00" * _BYTES_PER_SECOND


async def _collect_chunks(stream: AsyncGenerator[bytes]) -> list[bytes]:
    return [chunk async for chunk in stream]


@pytest.mark.parametrize("source_error", [RuntimeError("source failed"), BrokenPipeError()])
async def test_ffmpeg_stream_surfaces_stdin_feeder_error(source_error: Exception) -> None:
    """An input generator failure is surfaced after FFmpeg emits its buffered output."""

    async def failing_input() -> AsyncGenerator[bytes]:
        yield b"\x00" * _BYTES_PER_SECOND
        raise source_error

    with pytest.raises(AudioError, match="Error while feeding audio to FFmpeg") as err:
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=failing_input(),
                input_format=AudioFormat(
                    content_type=ContentType.PCM_S16LE,
                    sample_rate=44100,
                    bit_depth=16,
                    channels=2,
                ),
                output_format=_PCM_FORMAT,
            )
        )

    assert err.value.__cause__ is source_error


async def test_ffmpeg_stream_masks_the_source_in_the_error_of_a_failed_stream(
    tmp_path: Path,
) -> None:
    """The ffmpeg log tail in the error of a failed stream names no source."""
    missing_source = str(tmp_path / "missing.mp3")

    with pytest.raises(AudioError) as err:
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=missing_source,
                input_format=AudioFormat(content_type=ContentType.MP3),
                output_format=_PCM_FORMAT,
            )
        )

    assert "<FILE>" in str(err.value)
    assert str(tmp_path) not in str(err.value)
    assert "missing.mp3" not in str(err.value)


@pytest.mark.parametrize("bit_depth", [16, 24])
@pytest.mark.parametrize("zero_wav_data_size", [False, True])
async def test_ffmpeg_stream_writes_plain_wave_header(
    bit_depth: int, zero_wav_data_size: bool
) -> None:
    """A WAV stream starts with the plain PCM header, also above 16 bit."""
    frames = 4410
    output_format = AudioFormat(
        content_type=ContentType.WAV, sample_rate=44100, bit_depth=bit_depth, channels=2
    )

    async def audio_input() -> AsyncGenerator[bytes]:
        yield b"\x01\x02\x03\x04" * frames

    data = b"".join(
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=audio_input(),
                input_format=AudioFormat(
                    content_type=ContentType.PCM_S16LE,
                    sample_rate=44100,
                    bit_depth=16,
                    channels=2,
                ),
                output_format=output_format,
                zero_wav_data_size=zero_wav_data_size,
            )
        )
    )

    header = create_streaming_wave_header(output_format)
    assert header[4:8] == header[40:44] == b"\xff" * 4
    assert data[:40] == header[:40]
    assert data[40:44] == (bytes(4) if zero_wav_data_size else header[40:44])
    # format tag 1 (PCM): players such as Sonos refuse WAVE_FORMAT_EXTENSIBLE (0xFFFE)
    assert int.from_bytes(data[20:22], "little") == 1
    assert len(data) - len(header) == frames * 2 * bit_depth // 8


@pytest.mark.parametrize("bit_depth", [16, 24])
@pytest.mark.parametrize("zero_wav_data_size", [False, True])
async def test_ffmpeg_stream_declares_a_known_wave_size(
    bit_depth: int, zero_wav_data_size: bool
) -> None:
    """A WAV stream of a known size declares it, whatever an unknown size is declared as."""
    output_format = AudioFormat(
        content_type=ContentType.WAV, sample_rate=44100, bit_depth=bit_depth, channels=2
    )

    async def audio_input() -> AsyncGenerator[bytes]:
        yield b"\x01\x02\x03\x04" * 4410

    data = b"".join(
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=audio_input(),
                input_format=AudioFormat(
                    content_type=ContentType.PCM_S16LE,
                    sample_rate=44100,
                    bit_depth=16,
                    channels=2,
                ),
                output_format=output_format,
                zero_wav_data_size=zero_wav_data_size,
                wav_data_size=1_000_000,
            )
        )
    )

    assert int.from_bytes(data[4:8], "little") == 1_000_036
    assert data[36:40] == b"data"
    assert int.from_bytes(data[40:44], "little") == 1_000_000


def _limit_error() -> ProviderStreamLimitError:
    """Build a provider capacity error for a provider with a single stream slot."""
    provider = Mock(max_concurrent_streams=1, instance_id="spotify--test")
    provider.name = "Spotify"
    return ProviderStreamLimitError(provider, 5.0)


async def test_ffmpeg_stream_logs_provider_stream_limit_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A provider capacity error from the input generator is not logged as a warning."""
    limit_error = _limit_error()

    async def busy_input() -> AsyncGenerator[bytes]:
        yield b"\x00" * _BYTES_PER_SECOND
        raise limit_error

    caplog.set_level(logging.DEBUG)
    with pytest.raises(ProviderStreamLimitError) as err:
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=busy_input(),
                input_format=AudioFormat(
                    content_type=ContentType.PCM_S16LE,
                    sample_rate=44100,
                    bit_depth=16,
                    channels=2,
                ),
                output_format=_PCM_FORMAT,
            )
        )

    # the typed error still surfaces to the caller
    assert err.value is limit_error
    feeder_records = [
        record for record in caplog.records if "stdin feeder task ended" in record.getMessage()
    ]
    assert feeder_records
    assert all(record.levelno == logging.DEBUG for record in feeder_records)


async def _busy_input(limit_error: ProviderStreamLimitError) -> AsyncGenerator[bytes]:
    """Fail with the given capacity error before any audio is produced."""
    raise limit_error
    yield b""  # type: ignore[unreachable]  # pragma: no cover


async def test_ffmpeg_stream_keeps_provider_stream_limit_through_nested_stages() -> None:
    """A capacity error that crosses two FFmpeg stages still surfaces as itself."""
    limit_error = _limit_error()
    item_stream = get_ffmpeg_stream(
        audio_input=_busy_input(limit_error),
        input_format=_PCM_FORMAT,
        output_format=_PCM_FORMAT,
        filter_params=["volume=-3dB"],
    )

    with pytest.raises(ProviderStreamLimitError) as err:
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=item_stream,
                input_format=_PCM_FORMAT,
                output_format=AudioFormat(content_type=ContentType.FLAC),
            )
        )

    assert err.value is limit_error


@pytest.mark.parametrize("content_type", [ContentType.MP3, ContentType.FLAC])
async def test_ffmpeg_stream_keeps_provider_stream_limit_of_a_compressed_input(
    content_type: ContentType,
) -> None:
    """A capacity error before any compressed audio surfaces as itself, not as ffmpeg's exit."""
    limit_error = _limit_error()

    with pytest.raises(ProviderStreamLimitError) as err:
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=_busy_input(limit_error),
                input_format=AudioFormat(content_type=content_type),
                output_format=_PCM_FORMAT,
            )
        )

    assert err.value is limit_error


async def test_overlay_stream_keeps_provider_stream_limit(overlay_file: Path) -> None:
    """A capacity error in the main input surfaces as itself from the overlay mixer."""
    limit_error = _limit_error()

    with pytest.raises(ProviderStreamLimitError) as err:
        await _collect_chunks(
            get_ffmpeg_overlay_stream(
                audio_input=_busy_input(limit_error),
                overlay_input=str(overlay_file),
                pcm_format=_PCM_FORMAT,
            )
        )

    assert err.value is limit_error


async def test_ffmpeg_stream_keeps_a_source_refusal_and_logs_it_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A live source refusing the consumer surfaces as itself, without a feeder warning."""
    refusal = AudioSourceRefusedError("No AirPlay client is streaming to this receiver")

    async def refusing_input() -> AsyncGenerator[bytes]:
        raise refusal
        yield b""  # type: ignore[unreachable]  # pragma: no cover

    caplog.set_level(logging.DEBUG)
    with pytest.raises(AudioSourceRefusedError) as err:
        await _collect_chunks(
            get_ffmpeg_stream(
                audio_input=refusing_input(),
                input_format=_PCM_FORMAT,
                output_format=_PCM_FORMAT,
            )
        )

    assert err.value is refusal
    feeder_records = [
        record for record in caplog.records if "stdin feeder task ended" in record.getMessage()
    ]
    assert feeder_records
    assert all(record.levelno == logging.DEBUG for record in feeder_records)


async def test_ffmpeg_stream_ignores_cancelled_stdin_feeder() -> None:
    """A cancelled input generator ends the FFmpeg stream without an error."""

    async def cancelled_input() -> AsyncGenerator[bytes]:
        yield b"\x00" * _BYTES_PER_SECOND
        raise asyncio.CancelledError

    chunks = await _collect_chunks(
        get_ffmpeg_stream(
            audio_input=cancelled_input(),
            input_format=AudioFormat(
                content_type=ContentType.PCM_S16LE,
                sample_rate=44100,
                bit_depth=16,
                channels=2,
            ),
            output_format=_PCM_FORMAT,
        )
    )

    assert b"".join(chunks) == b"\x00" * _BYTES_PER_SECOND


async def test_cancelled_stdin_feeder_does_not_hang_on_a_full_pipe() -> None:
    """A cancelled stdin feeder blocked on a full pipe returns instead of waiting on the EOF."""

    async def endless_input() -> AsyncGenerator[bytes]:
        chunk = b"\x00" * (1024 * 1024)
        while True:
            yield chunk

    # nothing reads the output, so ffmpeg stops reading its input once stdout fills up
    ffmpeg = FFMpeg(
        audio_input=endless_input(), input_format=_PCM_FORMAT, output_format=_PCM_FORMAT
    )
    await ffmpeg.start()
    try:
        feeder = ffmpeg._stdin_feeder_task
        assert feeder is not None
        await asyncio.sleep(0.5)
        assert not feeder.done()
        feeder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(feeder, timeout=2)
    finally:
        await ffmpeg.close()


@pytest.mark.parametrize("buffer_stdin", [True, False])
async def test_ffmpeg_passes_buffer_stdin_on_to_its_process(buffer_stdin: bool) -> None:
    """The stdin of ffmpeg keeps a write buffer of ours unless it is started without one."""
    ffmpeg = FFMpeg(
        audio_input="-",
        input_format=_PCM_FORMAT,
        output_format=_PCM_FORMAT,
        buffer_stdin=buffer_stdin,
    )
    await ffmpeg.start()
    try:
        assert ffmpeg.proc is not None
        assert ffmpeg.proc.stdin is not None
        _, high = ffmpeg.proc.stdin.transport.get_write_buffer_limits()
        assert (high == 0) is not buffer_stdin
    finally:
        await ffmpeg.close()


async def test_ffmpeg_stream_ignores_early_stdin_close() -> None:
    """FFmpeg ending its input early does not report a source failure."""
    chunks = await _collect_chunks(
        get_ffmpeg_stream(
            audio_input=_silence(30),
            input_format=_PCM_FORMAT,
            output_format=_PCM_FORMAT,
            extra_input_args=["-t", "0.1"],
        )
    )

    assert chunks


async def test_overlay_stream_surfaces_stdin_feeder_error(overlay_file: Path) -> None:
    """A failure in the main input is surfaced after the mixed output is emitted."""

    async def failing_input() -> AsyncGenerator[bytes]:
        yield b"\x00" * _BYTES_PER_SECOND
        raise RuntimeError("source failed")

    with pytest.raises(AudioError, match="Error while feeding audio to FFmpeg") as err:
        await _collect_chunks(
            get_ffmpeg_overlay_stream(
                audio_input=failing_input(),
                overlay_input=str(overlay_file),
                pcm_format=_PCM_FORMAT,
            )
        )

    assert isinstance(err.value.__cause__, RuntimeError)


def _samples(pcm: bytes, channel: int | None = None) -> Sequence[int]:
    """Return the samples of the given PCM audio, optionally for one channel only."""
    samples = array("h")
    samples.frombytes(pcm)
    return samples if channel is None else samples[channel :: _PCM_FORMAT.channels]


def _rms(samples: Sequence[int]) -> float:
    """Return the RMS level of the given PCM samples."""
    return sqrt(sum(sample * sample for sample in samples) / len(samples))


async def _mix_overlay(overlay_input: Path) -> bytes:
    """Mix the given overlay source into 1 second of silence and return the result."""
    return b"".join(
        await _collect_chunks(
            get_ffmpeg_overlay_stream(
                audio_input=_silence(1),
                overlay_input=str(overlay_input),
                pcm_format=_PCM_FORMAT,
            )
        )
    )


async def test_overlay_stream_mixes_loops_and_preserves_length(overlay_file: Path) -> None:
    """The overlay is looped and mixed in while length, format and chunking stay intact."""
    chunks = await _collect_chunks(
        get_ffmpeg_overlay_stream(
            audio_input=_silence(3),
            overlay_input=str(overlay_file),
            pcm_format=_PCM_FORMAT,
            chunk_size=_BYTES_PER_SECOND,
        )
    )
    output = b"".join(chunks)
    # duration=first: output length exactly matches the 3s main input
    assert len(output) == 3 * _BYTES_PER_SECOND
    # all chunks except the last are exactly chunk_size
    assert all(len(chunk) == _BYTES_PER_SECOND for chunk in chunks[:-1])
    # the main input was pure silence, so any signal proves the overlay was mixed in;
    # signal in the third second proves the 1s overlay file was looped
    assert any(output[:_BYTES_PER_SECOND])
    assert any(output[2 * _BYTES_PER_SECOND :])


async def test_overlay_stream_does_not_mutate_pcm_format(overlay_file: Path) -> None:
    """Mixing an overlay leaves the caller's PCM format unchanged."""
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=48000,
        bit_depth=32,
        channels=2,
    )
    original_format = pcm_format.to_dict()

    async def silence() -> AsyncGenerator[bytes]:
        yield b"\x00" * pcm_format.pcm_sample_size

    await _collect_chunks(
        get_ffmpeg_overlay_stream(
            audio_input=silence(),
            overlay_input=str(overlay_file),
            pcm_format=pcm_format,
        )
    )

    assert pcm_format.to_dict() == original_format


async def test_overlay_stream_applies_volume(overlay_file: Path) -> None:
    """Overlay volume 0% silences the overlay entirely (gain is applied)."""
    output = b"".join(
        await _collect_chunks(
            get_ffmpeg_overlay_stream(
                audio_input=_silence(1),
                overlay_input=str(overlay_file),
                pcm_format=_PCM_FORMAT,
                overlay_volume=0,
            )
        )
    )
    assert len(output) == _BYTES_PER_SECOND
    assert not any(output)


async def test_overlay_stream_trims_leading_silence(
    overlay_file_with_silent_intro: Path,
) -> None:
    """A near-silent intro on the overlay source is trimmed so it plays immediately."""
    output = b"".join(
        await _collect_chunks(
            get_ffmpeg_overlay_stream(
                audio_input=_silence(1),
                overlay_input=str(overlay_file_with_silent_intro),
                pcm_format=_PCM_FORMAT,
            )
        )
    )
    assert len(output) == _BYTES_PER_SECOND
    # without trimming, the first second would be the overlay's silent intro;
    # the trim makes the tone play from the start, so the first second has signal
    assert any(output)


async def test_overlay_stream_level_is_independent_of_source_channel_count(
    overlay_file: Path, overlay_file_stereo: Path
) -> None:
    """A mono overlay source mixes in at the same level as an identical stereo one."""
    mono_level = _rms(_samples(await _mix_overlay(overlay_file)))
    stereo_level = _rms(_samples(await _mix_overlay(overlay_file_stereo)))
    assert mono_level > 0
    # left to FFmpeg, the mono source would be spread at 1/sqrt(2) per channel
    # and land a factor sqrt(2) (3 dB) below the stereo one
    assert mono_level == pytest.approx(stereo_level, rel=0.02)


async def test_overlay_stream_preserves_stereo_image(overlay_file_wide_stereo: Path) -> None:
    """A stereo overlay keeps its channels apart instead of being folded to dual mono."""
    output = await _mix_overlay(overlay_file_wide_stereo)
    # the source carries the tone on the left only, so a fold would leak it into the right
    assert _rms(_samples(output, channel=0)) > 0
    assert not any(_samples(output, channel=1))


# -- get_ffmpeg_overlay_stream with a live overlay --


def _live_overlay(
    audio: AsyncGenerator[bytes], audio_format: AudioFormat = _PCM_FORMAT
) -> LiveOverlay:
    """Return the audio as a live overlay."""
    return LiveOverlay(audio, audio_format, "ambient://sound_effect/rain")


async def _endless_overlay(closed: list[str]) -> AsyncGenerator[bytes]:
    """Yield silence for as long as it is asked for, and note when that is over."""
    try:
        while True:
            yield bytes(_BYTES_PER_SECOND // 10)
    finally:
        closed.append("overlay")


def _open_descriptors() -> int:
    """Return how many file descriptors this process has open."""
    return len(list(Path("/dev/fd").iterdir()))


async def _mix_live_overlay(overlay: LiveOverlay, music: bytes) -> bytes:
    """Mix a live overlay into the given music and return the result."""

    async def audio_input() -> AsyncGenerator[bytes]:
        yield music

    return b"".join(
        await _collect_chunks(get_ffmpeg_overlay_stream(audio_input(), overlay, _PCM_FORMAT))
    )


@pytest.mark.parametrize(
    ("overlay_format", "click"),
    [
        (_PCM_FORMAT, struct.pack("<2h", 16000, 16000)),
        (
            AudioFormat(
                content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=1
            ),
            struct.pack("<f", 0.5),
        ),
    ],
    ids=["format-of-the-music", "other-format"],
)
async def test_live_overlay_keeps_its_timing(overlay_format: AudioFormat, click: bytes) -> None:
    """A live overlay is mixed in from its first sample on, silence included."""
    half_second = bytes(overlay_format.pcm_sample_size // 2)

    async def overlay() -> AsyncGenerator[bytes]:
        yield half_second
        yield click
        while True:
            yield half_second

    output = await _mix_live_overlay(
        _live_overlay(overlay(), overlay_format), music=bytes(2 * _BYTES_PER_SECOND)
    )

    assert len(output) == 2 * _BYTES_PER_SECOND
    for channel in (0, 1):
        level = np.abs(np.asarray(_samples(output, channel)))
        assert level.max() > 8000
        assert level.argmax() == pytest.approx(_PCM_FORMAT.sample_rate // 2, abs=1)


@pytest.mark.parametrize("sound", ["overlay_file", "overlay_file_stereo"])
async def test_live_overlay_is_as_loud_as_a_file(
    sound: str, request: pytest.FixtureRequest
) -> None:
    """The same sound, mono or stereo, mixes in at one level: live or from a file."""
    path: Path = request.getfixturevalue(sound)
    with wave.open(str(path)) as wav:
        overlay_format = AudioFormat(
            content_type=ContentType.PCM_S16LE,
            sample_rate=wav.getframerate(),
            bit_depth=16,
            channels=wav.getnchannels(),
        )
        pcm = wav.readframes(wav.getnframes())

    async def overlay() -> AsyncGenerator[bytes]:
        yield pcm

    output = await _mix_live_overlay(
        _live_overlay(overlay(), overlay_format), music=bytes(_BYTES_PER_SECOND)
    )

    file_level = _rms(_samples(await _mix_overlay(path)))
    assert file_level > 0
    assert _rms(_samples(output)) == pytest.approx(file_level, rel=0.02)


@pytest.mark.parametrize(
    ("ending", "reason"),
    [("ends", None), ("fails", "boom"), ("stalls", "TimeoutError")],
)
async def test_music_plays_on_without_a_live_overlay_that_stops(
    ending: str,
    reason: str | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The music comes out complete when its live overlay ends, fails or gives nothing more."""
    monkeypatch.setattr(ffmpeg_helper, "LIVE_OVERLAY_TIMEOUT", 0.05)
    music = bytes(range(256)) * (3 * _BYTES_PER_SECOND // 256)

    async def overlay() -> AsyncGenerator[bytes]:
        yield bytes(_BYTES_PER_SECOND)
        if ending == "fails":
            raise RuntimeError("boom")
        if ending == "stalls":
            await asyncio.Event().wait()

    assert await _mix_live_overlay(_live_overlay(overlay()), music) == music

    warnings = [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]
    if reason is None:
        assert not warnings
    else:
        (warning,) = warnings
        assert "ambient://sound_effect/rain" in warning
        assert reason in warning


async def test_live_overlay_is_closed_when_the_consumer_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mix that is stopped halfway closes its live overlay first and leaves nothing open."""
    closed: list[str] = []
    close_ffmpeg = FFMpeg.close

    async def close(ffmpeg: FFMpeg) -> None:
        closed.append("ffmpeg")
        await close_ffmpeg(ffmpeg)

    monkeypatch.setattr(FFMpeg, "close", close)
    # held here, so it is the stream that closes it and not the garbage collector
    overlay = _endless_overlay(closed)
    descriptors = _open_descriptors()

    stream = get_ffmpeg_overlay_stream(_silence(60), _live_overlay(overlay), _PCM_FORMAT)
    await anext(stream)
    await stream.aclose()

    # ffmpeg can not exit while it waits for the audio of an overlay
    assert closed == ["overlay", "ffmpeg"]
    assert _open_descriptors() <= descriptors


async def test_live_overlay_is_closed_when_the_main_audio_fails() -> None:
    """A failure in the main audio surfaces as it does with a file, and closes the overlay."""
    closed: list[str] = []
    overlay = _endless_overlay(closed)

    async def failing_input() -> AsyncGenerator[bytes]:
        yield bytes(_BYTES_PER_SECOND)
        raise RuntimeError("source failed")

    with pytest.raises(AudioError, match="Error while feeding audio to FFmpeg") as err:
        await _collect_chunks(
            get_ffmpeg_overlay_stream(failing_input(), _live_overlay(overlay), _PCM_FORMAT)
        )

    assert isinstance(err.value.__cause__, RuntimeError)
    assert closed == ["overlay"]


async def test_live_overlay_is_closed_once_ffmpeg_is_done(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A live overlay does not wait for a player that has yet to read the end of the mix."""
    closed: list[str] = []
    overlay = _endless_overlay(closed)

    async def short_music() -> AsyncGenerator[bytes]:
        yield bytes(_BYTES_PER_SECOND // 10)

    stream = get_ffmpeg_overlay_stream(short_music(), _live_overlay(overlay), _PCM_FORMAT)
    await anext(stream)
    async with asyncio.timeout(10):
        while not closed:
            await asyncio.sleep(0.01)
    await stream.aclose()

    assert "ambient://sound_effect/rain" not in caplog.text


async def test_live_overlay_outlasts_a_paused_player(monkeypatch: pytest.MonkeyPatch) -> None:
    """A live overlay is not taken for one that stalls while nobody reads the mix."""
    monkeypatch.setattr(ffmpeg_helper, "LIVE_OVERLAY_TIMEOUT", 0.05)
    closed: list[str] = []

    stream = get_ffmpeg_overlay_stream(
        _silence(60), _live_overlay(_endless_overlay(closed)), _PCM_FORMAT
    )
    await anext(stream)
    await asyncio.sleep(0.3)

    assert not closed
    await stream.aclose()


# -- overlay volume filter --


def test_overlay_volume_filter_compensates_where_a_mono_source_is_widened() -> None:
    """The widening to a front pair costs a mono source level, so there it is scaled up."""
    stereo_output = _get_overlay_volume_filter(100, 2)
    assert "nb_channels" in stereo_output
    # a comma would read as the end of this filter in the graph
    assert "," not in stereo_output
    # a mono source keeps its level when it is not widened
    assert _get_overlay_volume_filter(100, 1) == "volume=1.0"
    # in 5.1 and 7.1 it plays on the front pair, widened as for stereo
    assert _get_overlay_volume_filter(100, 6) == stereo_output
    assert _get_overlay_volume_filter(100, 8) == stereo_output


def test_overlay_mixer_loops_its_source() -> None:
    """The overlay source is looped for as long as the main stream runs."""
    (overlay,) = _build_overlay_mixer("/sound.wav", _PCM_FORMAT, 100).inputs
    # a local file has nothing to reconnect to
    assert overlay.input_args == ["-stream_loop", "-1"]


def test_overlay_mixer_reconnects_for_http_sources() -> None:
    """An http overlay source additionally gets the reconnect options."""
    (overlay,) = _build_overlay_mixer("http://host/sound.mp3", _PCM_FORMAT, 100).inputs
    assert "-reconnect" in overlay.input_args
    assert _user_agents(overlay.input_args) == [MASS_USER_AGENT]
    assert overlay.input_args[-2:] == ["-stream_loop", "-1"]


def test_overlay_mixer_skips_tls_verification_only_when_asked() -> None:
    """An https overlay source opts out of certificate verification on request."""
    url = "https://example.com/fx.mp3"
    (unverified,) = _build_overlay_mixer(url, _PCM_FORMAT, 100, verify_ssl=False).inputs
    (default,) = _build_overlay_mixer(url, _PCM_FORMAT, 100).inputs
    pair = ["-tls_verify", "0"]
    assert any(unverified.input_args[i : i + 2] == pair for i in range(len(unverified.input_args)))
    assert "-tls_verify" not in default.input_args


def test_overlay_args_probe_the_main_input_and_add_no_filters() -> None:
    """Both inputs are read under our own limits and no filter is injected on top."""
    args = get_ffmpeg_args(
        _PCM_FORMAT, _PCM_FORMAT, [_build_overlay_mixer("/sound.wav", _PCM_FORMAT, 100)]
    )
    main_input = args.index("-i")
    # the limits must reach the main input, which is the first one, and the overlay
    assert args.index("-probesize") < main_input
    assert args.count("-probesize") == 2
    assert args.index("-stream_loop") > main_input
    # the overlay format matches the output, so nothing gets resampled or reconformed
    assert "-af" not in args
    assert args.count("-filter_complex") == 1
    assert not any(arg.startswith(("pan=", "aresample=resampler=")) for arg in args)


@pytest.mark.parametrize(
    "extra_input_args",
    [
        # the concat demuxer brings its own -f, and needs the whitelist for the listed files
        ["-safe", "0", "-f", "concat", "-i", "/list.txt"],
        # a caller raising the probe limits relies on its own values landing last
        ["-probesize", "65536", "-analyzeduration", "5000000"],
    ],
    ids=["caller-supplied-input-format", "caller-raised-probe-limits"],
)
def test_read_args_lead_the_main_input(extra_input_args: list[str]) -> None:
    """Every main input is opened under our read limits, which the caller may override."""
    args = get_ffmpeg_args(_PCM_FORMAT, _PCM_FORMAT, [], extra_input_args=extra_input_args)
    start = args.index("-protocol_whitelist")
    end = start + len(_INPUT_READ_ARGS)
    assert args[start:end] == _INPUT_READ_ARGS
    # the caller's args follow ours within the same input group, so theirs win on a conflict
    assert args[end : end + len(extra_input_args)] == extra_input_args
    # exactly one input either way: we add ours only when the caller brings none
    assert args.count("-i") == 1


def _write_tone(path: Path) -> None:
    """Write a 1 second stereo sine tone wav to the given path."""
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("input_template", "opens"),
    [
        ("{tone}", True),
        ("file://{tone}", False),
        ("file:{tone}", False),
        ("concat:{tone}|{tone}", False),
    ],
    ids=["local-path", "file-url", "file-url-without-host", "concat-protocol"],
)
def test_url_input_does_not_open_local_files(
    tmp_path: Path, input_template: str, opens: bool
) -> None:
    """Only a plain local path opens a local file: a URL input stays on the network."""
    tone = tmp_path / "tone.wav"
    _write_tone(tone)
    wav_format = AudioFormat(content_type=ContentType.WAV)
    args = get_ffmpeg_args(
        wav_format,
        _PCM_FORMAT,
        [],
        input_path=input_template.format(tone=tone),
        output_path=str(tmp_path / "out.wav"),
    )

    result = subprocess.run([*args, "-y"], capture_output=True, text=True, check=False)  # noqa: S603

    assert (result.returncode == 0) is opens, result.stderr


def test_concat_demuxer_plays_local_parts(tmp_path: Path) -> None:
    """A list of parts plays through the concat demuxer without the concat protocol."""
    parts = [tmp_path / "part1.wav", tmp_path / "part2.wav"]
    for part in parts:
        _write_tone(part)
    filelist = tmp_path / "parts.txt"
    filelist.write_text(build_concat_filelist([str(part) for part in parts]))
    out = tmp_path / "out.wav"
    args = get_ffmpeg_args(
        AudioFormat(content_type=ContentType.WAV),
        _PCM_FORMAT,
        [],
        input_path=str(filelist),
        output_path=str(out),
        extra_input_args=["-safe", "0", "-f", "concat", "-i", str(filelist)],
    )

    result = subprocess.run([*args, "-y"], capture_output=True, text=True, check=False)  # noqa: S603

    assert result.returncode == 0, result.stderr
    # both parts of one second each made it into the output
    assert out.stat().st_size > 1.9 * _BYTES_PER_SECOND


# -- _log_reader_task (decode-error flood guard) --


class _FakeStream:
    """Stand-in for a StreamReader/StreamWriter: already closed/at EOF, nothing to drain."""

    def is_closing(self) -> bool:
        return True

    def at_eof(self) -> bool:
        return True


class _FakeProc:
    """Minimal stand-in for asyncio.subprocess.Process — just enough for close() to run."""

    def __init__(self) -> None:
        self.pid = 12345
        self.returncode: int | None = None
        self.stdin: _FakeStream | None = _FakeStream()
        self.stdout = _FakeStream()

    async def communicate(self) -> tuple[bytes, bytes]:
        self.returncode = 0
        return b"", b""

    def send_signal(self, _sig: int) -> None:
        pass


class _FakeProcRacingExit(_FakeProc):
    """A no-stdin process that has already exited, so send_signal raises ProcessLookupError."""

    def __init__(self) -> None:
        super().__init__()
        # no stdin routes close() down the send_signal(SIGINT) branch
        self.stdin = None

    def send_signal(self, _sig: int) -> None:
        raise ProcessLookupError("no such process")


async def test_log_reader_reports_decode_errors_once_and_aborts() -> None:
    """
    Crossing the decode-error threshold logs a single line and aborts the stream.

    Regression test: previously every stderr line was re-promoted to ERROR for the
    rest of the process once 50 "Invalid data" lines were seen, flooding the log
    with thousands of lines for a single corrupted file.
    """
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)

    async def fake_stderr() -> AsyncGenerator[str]:
        for _ in range(60):
            yield "Invalid data found when processing input"
        # noise that a genuinely corrupted stream keeps emitting after the threshold;
        # none of this should reach ERROR level under the fix
        for _ in range(20):
            yield "Reserved bit set."

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    error_lines: list[str] = []
    ffmpeg.logger.error = lambda msg, *args: error_lines.append(msg % args if args else msg)  # type: ignore[method-assign]

    await ffmpeg._log_reader_task()
    assert ffmpeg._abort_task is not None
    await ffmpeg._abort_task

    assert error_lines == ["Excessive decode errors (50+) for this stream; aborting"]
    assert ffmpeg.closed


async def test_log_reader_below_threshold_does_not_abort() -> None:
    """A handful of decode errors, well under the threshold, triggers no report or abort."""
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)

    async def fake_stderr() -> AsyncGenerator[str]:
        for _ in range(10):
            yield "Invalid data found when processing input"
        yield "Reserved bit set."

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    error_lines: list[str] = []
    ffmpeg.logger.error = lambda msg, *args: error_lines.append(msg % args if args else msg)  # type: ignore[method-assign]

    await ffmpeg._log_reader_task()

    assert error_lines == []
    assert ffmpeg._abort_task is None
    assert not ffmpeg.closed


async def test_log_reader_abort_does_not_self_deadlock() -> None:
    """
    The detached abort task can close() the reader's own process without a self-await.

    Regression test for the deadlock this PR reintroduces abort-on-close around:
    close() does ``await asyncio.wait_for(self._stderr_reader_task, 5)``, and
    ``_stderr_reader_task`` here is wired to the very task running
    ``_log_reader_task`` — the same setup ``start()`` uses in production. If the
    abort were awaited inline from within ``_log_reader_task`` instead of via a
    detached task, that task would be awaiting itself, which asyncio turns into
    ``RuntimeError: Task cannot await on itself`` rather than a hang.
    """
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)
    ffmpeg.proc = _FakeProc()  # type: ignore[assignment]

    async def fake_stderr() -> AsyncGenerator[str]:
        for _ in range(50):
            yield "Invalid data found when processing input"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    reader_task = asyncio.create_task(ffmpeg._log_reader_task())
    ffmpeg._stderr_reader_task = reader_task

    await asyncio.wait_for(reader_task, timeout=2)
    assert ffmpeg._abort_task is not None
    await asyncio.wait_for(ffmpeg._abort_task, timeout=2)

    assert ffmpeg.closed


async def test_abort_survives_send_signal_racing_process_exit() -> None:
    """
    The fire-and-forget abort must not crash if the process exits before it is signalled.

    close() sends SIGINT to no-stdin processes, which raises ProcessLookupError when the
    process already exited between the returncode check and the signal. The abort task is
    never awaited by a caller, so that race must be swallowed inside close() rather than
    escaping as an untracked "Task exception was never retrieved".
    """
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)
    ffmpeg.proc = _FakeProcRacingExit()  # type: ignore[assignment]

    async def fake_stderr() -> AsyncGenerator[str]:
        for _ in range(50):
            yield "Invalid data found when processing input"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    reader_task = asyncio.create_task(ffmpeg._log_reader_task())
    ffmpeg._stderr_reader_task = reader_task

    await asyncio.wait_for(reader_task, timeout=2)
    assert ffmpeg._abort_task is not None
    # must complete without propagating ProcessLookupError
    await asyncio.wait_for(ffmpeg._abort_task, timeout=2)

    assert ffmpeg.closed


# -- _log_reader_task (source duration) --


@pytest.mark.parametrize(
    ("extra_input_args", "expected_duration"),
    [([], 30.0), (["-stream_loop", "-1"], None)],
)
async def test_log_reader_takes_no_duration_from_a_looping_input(
    extra_input_args: list[str], expected_duration: float | None
) -> None:
    """The duration of an input is parsed, unless it loops: then it is that of one pass."""
    ffmpeg = FFMpeg(
        audio_input="-",
        input_format=_PCM_FORMAT,
        output_format=_PCM_FORMAT,
        extra_input_args=extra_input_args,
    )

    async def fake_stderr() -> AsyncGenerator[str]:
        yield "[mp3 @ 0x7c91010000] Estimating duration from bitrate, this may be inaccurate"
        yield "  Duration: 00:00:30.00, start: 0.000000, bitrate: 1103 kb/s"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    await ffmpeg._log_reader_task()

    assert ffmpeg.parsed_duration == expected_duration
    assert ffmpeg.duration_estimated is (expected_duration is not None)


# -- _log_reader_task (relayed ffmpeg lines) --


async def test_log_reader_relays_opened_sources_masked_and_reconnects_as_is() -> None:
    """An opened url or file is logged masked, a reconnect line unchanged."""
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)

    async def fake_stderr() -> AsyncGenerator[str]:
        yield "[in#0/hls @ 0x76b2c20000] Opening 'https://example.com/live/seg1.ts?token=abc' for reading"
        yield "[in#0/hls @ 0x761ec1c000] Opening '/media/music/live/seg0.ts' for reading"
        yield "[in#0 @ 0x761ec1c000] Opening '/media/My Music/AC - Live/01 Song.flac' for reading"
        yield '[in#0 @ 0x761ec1c000] Opening "https://example.com/live/my station.m3u8" for reading'
        yield "[http @ 0x7a5d018000] Will reconnect at 0 in 1 second(s)."
        yield "[http @ 0x7a5d018000] Will reconnect at 0 in 1 second(s), error='Connection refused'."

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    debug_lines: list[str] = []
    ffmpeg.logger.debug = lambda msg, *args: debug_lines.append(msg % args if args else msg)  # type: ignore[method-assign]

    await ffmpeg._log_reader_task()

    assert debug_lines == [
        "FFmpeg: [in#0/hls @ 0x76b2c20000] Opening '<URL>' for reading",
        "FFmpeg: [in#0/hls @ 0x761ec1c000] Opening '<FILE>' for reading",
        "FFmpeg: [in#0 @ 0x761ec1c000] Opening '<FILE>' for reading",
        'FFmpeg: [in#0 @ 0x761ec1c000] Opening "<URL>" for reading',
        "FFmpeg: [http @ 0x7a5d018000] Will reconnect at 0 in 1 second(s).",
        "FFmpeg: [http @ 0x7a5d018000] Will reconnect at 0 in 1 second(s), error='Connection refused'.",
    ]


async def test_log_reader_masks_the_url_of_an_http_request_at_verbose(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The path and query of a url that ffmpeg requests are masked, also without a dot."""
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)

    async def fake_stderr() -> AsyncGenerator[str]:
        yield "[http @ 0x74fac0c540] request: GET /universal?UserId=u1&api_key=abc123 HTTP/1.1"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]
    caplog.set_level(VERBOSE_LOG_LEVEL, logger=ffmpeg.logger.name)

    await ffmpeg._log_reader_task()

    assert "request: GET <URL> " in caplog.text
    assert "abc123" not in caplog.text


async def test_log_reader_masks_the_decryption_key_and_credential_headers_at_verbose(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The key and the credential headers that ffmpeg echoes or sends are masked."""
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)

    async def fake_stderr() -> AsyncGenerator[str]:
        # the option echoes and the headers of a request, as ffmpeg logs them at debug level
        yield "Reading option '-decryption_key' ... matched as AVOption 'decryption_key' with argument '00112233445566778899aabbccddeeff'."
        yield "Reading option '-headers' ... matched as AVOption 'headers' with argument 'Cookie: domand_bid=secret1"
        yield "Authorization: Bearer secret2"
        yield "'."
        yield "Accept: */*"
        yield "cookie: domand_bid=secret1"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]
    caplog.set_level(VERBOSE_LOG_LEVEL, logger=ffmpeg.logger.name)

    await ffmpeg._log_reader_task()

    assert [record.getMessage() for record in caplog.records] == [
        "Reading option '-decryption_key' ... matched as AVOption 'decryption_key' with argument '<KEY>'.",
        "Reading option '-headers' ... matched as AVOption 'headers' with argument 'Cookie: <SECRET>",
        "Authorization: <SECRET>",
        "'.",
        "Accept: */*",
        "cookie: <SECRET>",
    ]


def test_mask_ffmpeg_log_masks_a_credential_header_up_to_the_end_of_its_line() -> None:
    """A credential header in a log tail of several lines leaves the lines after it intact."""
    log_tail = "Cookie: domand_bid=secret1\n[http @ 0x7a5d018000] HTTP error 403 Forbidden"

    assert mask_ffmpeg_log(log_tail) == (
        "Cookie: <SECRET>\n[http @ 0x7a5d018000] HTTP error 403 Forbidden"
    )


async def test_start_logs_the_args_with_the_secret_option_values_masked(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The logged command line shows a placeholder for the decryption key and the headers."""

    async def start_without_process(self: AsyncProcess) -> None:
        """Leave the process unstarted."""

    async def no_stderr() -> AsyncGenerator[str]:
        return
        yield

    monkeypatch.setattr(AsyncProcess, "start", start_without_process)
    ffmpeg = FFMpeg(
        audio_input="https://example.com/track.mp4?token=abc",
        input_format=AudioFormat(content_type=ContentType.MP4, codec_type=ContentType.AAC),
        output_format=_PCM_FORMAT,
        extra_input_args=[
            "-decryption_key",
            "00112233445566778899aabbccddeeff",
            "-headers",
            "User-Agent: test\r\nCookie: domand_bid=secret1\r\n",
        ],
    )
    ffmpeg.iter_stderr = no_stderr  # type: ignore[method-assign]
    caplog.set_level(VERBOSE_LOG_LEVEL, logger=ffmpeg.logger.name)

    await ffmpeg.start()
    assert ffmpeg._stderr_reader_task is not None
    await ffmpeg._stderr_reader_task

    assert " -decryption_key <KEY> -headers <HEADERS> " in caplog.text
    assert " -i <URL> " in caplog.text
    assert "00112233445566778899aabbccddeeff" not in caplog.text
    assert "secret1" not in caplog.text


# -- _log_reader_task (concat-demuxer demux-error gating) --


async def test_log_reader_ignores_demuxing_error_without_concat_demuxer() -> None:
    """A demux error from a non-concat input (e.g. HTTP reconnect at EOF) is not fatal."""
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)

    async def fake_stderr() -> AsyncGenerator[str]:
        yield "[in#0/mp3 @ 0x600000e58fc0] Error during demuxing: Input/output error"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    await ffmpeg._log_reader_task()

    assert ffmpeg.concat_error is False


async def test_log_reader_sets_concat_error_for_concat_demuxer() -> None:
    """A demux error while the concat demuxer is in use still marks the stream as failed."""
    ffmpeg = FFMpeg(
        audio_input="-",
        input_format=_PCM_FORMAT,
        output_format=_PCM_FORMAT,
        extra_input_args=["-safe", "0", "-f", "concat"],
    )

    async def fake_stderr() -> AsyncGenerator[str]:
        yield "[concat @ 0x600000e58fc0] Error during demuxing: Input/output error"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    await ffmpeg._log_reader_task()

    assert ffmpeg.concat_error is True


# -- _build_filtergraph_args (DSP chain assembly) --


def test_build_filtergraph_all_simple_uses_af() -> None:
    """A chain of plain filters renders to a single -af comma chain."""
    assert _build_filtergraph_args(["equalizer=x", "volume=3dB"]) == (
        [],
        ["-af", "equalizer=x,volume=3dB"],
    )


def test_build_filtergraph_empty_returns_no_args() -> None:
    """An empty chain produces no ffmpeg arguments."""
    assert _build_filtergraph_args([]) == ([], [])


def test_build_filtergraph_single_complex_fragment() -> None:
    """A complex fragment renders a labelled -filter_complex graph with -map."""
    result = _build_filtergraph_args(
        [ComplexFilter("afir=irnorm=1", [ComplexFilterInput("/ir.wav", "aresample=48000")])]
    )
    assert result == (
        [*_INPUT_READ_ARGS, "-i", "/ir.wav"],
        [
            "-filter_complex",
            "[1:a]aresample=48000[dsp1];[0:a][dsp1]afir=irnorm=1[dsp2]",
            "-map",
            "[dsp2]",
        ],
    )


def test_build_filtergraph_complex_between_simple_runs() -> None:
    """Simple runs on either side of a complex fragment weave into labelled pads."""
    result = _build_filtergraph_args(
        [
            "equalizer=x",
            ComplexFilter("afir=irnorm=1", [ComplexFilterInput("/ir.wav", "aresample=48000")]),
            "volume=2dB",
        ]
    )
    assert result == (
        [*_INPUT_READ_ARGS, "-i", "/ir.wav"],
        [
            "-filter_complex",
            "[0:a]equalizer=x[dsp1];[1:a]aresample=48000[dsp2];"
            "[dsp1][dsp2]afir=irnorm=1[dsp3];[dsp3]volume=2dB[dsp4]",
            "-map",
            "[dsp4]",
        ],
    )


def test_build_filtergraph_url_input_stays_on_the_network() -> None:
    """An extra input read from a URL gets the network-only read args."""
    input_args, _ = _build_filtergraph_args(
        [ComplexFilter("amix", [ComplexFilterInput("https://example.com/chime.mp3")])]
    )
    assert input_args == [*_URL_INPUT_READ_ARGS, "-i", "https://example.com/chime.mp3"]


def test_build_filtergraph_multiple_inputs() -> None:
    """A fragment with several inputs numbers them in order and feeds them to the body."""
    result = _build_filtergraph_args(
        [ComplexFilter("amerge", [ComplexFilterInput("/a.wav"), ComplexFilterInput("/b.wav")])]
    )
    assert result == (
        [*_INPUT_READ_ARGS, "-i", "/a.wav", *_INPUT_READ_ARGS, "-i", "/b.wav"],
        ["-filter_complex", "[0:a][1:a][2:a]amerge[dsp1]", "-map", "[dsp1]"],
    )


def test_build_filtergraph_input_args_precede_the_input() -> None:
    """An input's own ffmpeg options are emitted directly before its -i."""
    result = _build_filtergraph_args(
        [
            ComplexFilter(
                "amix=inputs=2",
                [ComplexFilterInput("/loop.wav", input_args=["-stream_loop", "-1"])],
            )
        ]
    )
    assert result == (
        [*_INPUT_READ_ARGS, "-stream_loop", "-1", "-i", "/loop.wav"],
        ["-filter_complex", "[0:a][1:a]amix=inputs=2[dsp1]", "-map", "[dsp1]"],
    )


def test_get_ffmpeg_args_uses_af_without_complex_filter() -> None:
    """Plain filter chains keep the -af path (no -filter_complex/-map)."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16, channels=2
    )
    args = get_ffmpeg_args(fmt, fmt, ["volume=-1dB"])
    assert "-af" in args
    assert "-filter_complex" not in args


def test_get_ffmpeg_args_uses_filter_complex_with_complex_filter() -> None:
    """A complex fragment switches the whole chain to -filter_complex with -map."""
    fmt = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16, channels=2
    )
    args = get_ffmpeg_args(
        fmt, fmt, [ComplexFilter("afir=irnorm=1", [ComplexFilterInput("/ir.wav")])]
    )
    assert "-filter_complex" in args
    assert "-map" in args
    assert "-af" not in args
    # the impulse response is a real input, so it never passes through graph quoting
    assert args.count("-i") == 2
    assert args.index("/ir.wav") > args.index("-i")


def _rms_db(path: Path) -> float:
    """Return the overall RMS level of an audio file in dB via ffmpeg astats."""
    output = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-af",
            "astats=measure_perchannel=none",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    for line in output.splitlines():
        if "RMS level dB" in line:
            return float(line.split("RMS level dB:")[-1])
    raise AssertionError("no RMS level in astats output")


def test_filtergraph_complex_runs_in_ffmpeg(tmp_path: Path) -> None:
    """The generated -filter_complex graph is valid and an identity IR passes audio through."""
    main = tmp_path / "main.wav"
    ir = tmp_path / "ir.wav"
    out = tmp_path / "out.wav"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=1:sample_rate=48000",
            "-ac",
            "2",
            str(main),
        ],
        check=True,
        capture_output=True,
    )
    # a single-sample impulse is the identity IR: convolving with it returns the input
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "aevalsrc=eq(n\\,0):d=0.01:s=48000:c=stereo",
            str(ir),
        ],
        check=True,
        capture_output=True,
    )
    input_args, filter_args = _build_filtergraph_args(
        [ComplexFilter("afir=irnorm=1", [ComplexFilterInput(str(ir), "aresample=48000")])]
    )
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(main),
            *input_args,
            *filter_args,
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert out.exists()
    # identity IR => output level matches input level
    assert abs(_rms_db(out) - _rms_db(main)) < 0.5


@pytest.mark.parametrize("stream_rate", [44100, 96000])
def test_convolution_keeps_its_level_at_another_stream_rate(
    tmp_path: Path, stream_rate: int
) -> None:
    """A one tap identity IR stored at 48 kHz passes a stream of any rate at its own level."""
    main = tmp_path / "main.wav"
    out = tmp_path / "out.wav"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            # a tone on the left only, so a stream narrowed to mono changes its level
            f"aevalsrc=0.5*sin(2*PI*1000*t)|0:duration=1:sample_rate={stream_rate}",
            str(main),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "f32le",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-i",
            "-",
            "-c:a",
            "pcm_f32le",
            str(tmp_path / "abc123.wav"),
        ],
        input=array("f", [1.0]).tobytes(),
        check=True,
        capture_output=True,
    )
    stream_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=stream_rate, bit_depth=32, channels=2
    )
    input_args, filter_args = _build_filtergraph_args(
        [
            *filter_to_ffmpeg_params(
                ConvolutionFilter(enabled=True, ir_id="abc123"),
                stream_format,
                ir_dir=str(tmp_path),
                irs={"abc123": {"channels": 1, "sample_rate": 48000}},
            )
        ]
    )
    # afir spins without output when its IR reaches it empty, so the run is bounded
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(main),
            *input_args,
            *filter_args,
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert abs(_rms_db(out) - _rms_db(main)) < 0.1


def test_mono_source_keeps_its_level_when_widened_to_stereo(tmp_path: Path) -> None:
    """Widening a mono source to stereo duplicates it, where a rematrix would cost 3 dB."""
    main = tmp_path / "mono.wav"
    out = tmp_path / "stereo.wav"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=1:sample_rate=44100",
            "-ac",
            "1",
            str(main),
        ],
        check=True,
        capture_output=True,
    )
    args = get_ffmpeg_args(
        AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16, channels=1),
        AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16, channels=2),
        [],
        input_path=str(main),
        output_path=str(out),
    )
    result = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603

    assert result.returncode == 0, result.stderr
    assert abs(_rms_db(out) - _rms_db(main)) < 0.5


_FFMPEG_VERSION_OUTPUT = (
    "ffmpeg version {} Copyright (c) 2000-2025 the FFmpeg developers\n"
    "configuration: --enable-libsoxr\n"
)


def _fake_ffmpeg_version(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Answer the version probe with canned output."""

    async def _check_output(
        *_args: str, _env: dict[str, str] | None = None, _timeout: float | None = None
    ) -> tuple[int, bytes]:
        return (0, _FFMPEG_VERSION_OUTPUT.format(version).encode())

    monkeypatch.setattr("music_assistant.helpers.ffmpeg.check_output", _check_output)


@pytest.mark.parametrize("version", ["7.0", "7.1.1"])
async def test_check_ffmpeg_version_refuses_a_build_before_8(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    """A build before 8.0 lacks `-readrate_catchup`, which every pacing profile passes."""
    _fake_ffmpeg_version(monkeypatch, version)

    with pytest.raises(AudioError, match="is not supported"):
        await check_ffmpeg_version()


@pytest.mark.parametrize("version", ["8.0", "9.0.1"])
async def test_check_ffmpeg_version_accepts_a_build_from_8_on(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    """A build from 8.0 on passes the check and has its version cached."""
    _fake_ffmpeg_version(monkeypatch, version)

    await check_ffmpeg_version()

    assert get_global_cache_value(CACHE_ATTR_FFMPEG_VERSION) == version


# -- probe_audio_stream --


class _FakeProbeProcess:
    """Stand-in for the ffprobe AsyncProcess that records how it was run."""

    def __init__(self, output: bytes = b"", exit_code: int = 0, hang: bool = False) -> None:
        """Initialize the fake with the output and exit code ffprobe should produce."""
        self.output = output
        self.exit_code = exit_code
        self.hang = hang
        self.args: list[str] = []
        self.returncode: int | None = None
        self.killed = False

    def __call__(self, args: list[str], **_kwargs: object) -> _FakeProbeProcess:
        """Act as the AsyncProcess constructor."""
        self.args = args
        return self

    async def start(self) -> None:
        """Start the fake process."""

    async def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        """Return the configured output, or never finish when hanging."""
        if self.hang:
            await asyncio.wait_for(asyncio.Event().wait(), timeout)
        self.returncode = self.exit_code
        return self.output, b""

    async def kill(self) -> None:
        """Record that the process was killed."""
        self.killed = True


def _probe_output(**stream: object) -> bytes:
    """Return ffprobe json output describing a single stream."""
    return json.dumps({"programs": [], "streams": [stream]}).encode()


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        (
            {
                "codec_name": "flac",
                "sample_fmt": "s32",
                "sample_rate": "48000",
                "channels": 2,
                "bits_per_raw_sample": "24",
            },
            FFMpegStreamInfo(codec=ContentType.FLAC, sample_rate=48000, bit_depth=24, channels=2),
        ),
        (
            {
                "codec_name": "alac",
                "sample_fmt": "s16p",
                "sample_rate": "44100",
                "channels": 2,
                "bits_per_raw_sample": "16",
            },
            FFMpegStreamInfo(codec=ContentType.ALAC, sample_rate=44100, bit_depth=16, channels=2),
        ),
        (
            {"codec_name": "alac", "sample_fmt": "s16p", "sample_rate": "44100", "channels": 2},
            FFMpegStreamInfo(codec=ContentType.ALAC, sample_rate=44100, bit_depth=16, channels=2),
        ),
        (
            {"codec_name": "aac", "sample_fmt": "fltp", "sample_rate": "48000", "channels": 1},
            FFMpegStreamInfo(codec=ContentType.AAC, sample_rate=48000, channels=1),
        ),
        (
            {
                "codec_name": "eac3",
                "profile": "Dolby Digital Plus + Dolby Atmos",
                "sample_fmt": "fltp",
                "sample_rate": "48000",
                "channels": 6,
                "bit_rate": "768000",
                "duration": "254.240000",
            },
            FFMpegStreamInfo(
                codec=ContentType.EAC3,
                sample_rate=48000,
                bit_rate=768,
                channels=6,
                profile="Dolby Digital Plus + Dolby Atmos",
                duration=254.24,
            ),
        ),
    ],
    ids=["flac-24-48", "alac-16-44", "alac-from-sample-fmt", "aac-lossy", "eac3-atmos"],
)
def test_parse_ffprobe_stream_info(stream: dict[str, object], expected: FFMpegStreamInfo) -> None:
    """The raw sample depth wins; the sample format only counts for lossless codecs."""
    assert _parse_ffprobe_stream_info(_probe_output(**stream)) == expected


@pytest.mark.parametrize(
    "output",
    [b"", b"not json", b'{"programs": [], "streams": []}', b'{"streams": [{"channels": 2}]}'],
    ids=["empty", "garbage", "no-audio-stream", "no-codec"],
)
def test_parse_ffprobe_stream_info_rejects_unusable_output(output: bytes) -> None:
    """Output that does not describe an audio stream yields nothing."""
    assert _parse_ffprobe_stream_info(output) is None


async def test_probe_audio_stream_opens_the_input_like_the_decoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe reads with the decoder's input options plus the source's own args."""
    proc = _FakeProbeProcess(
        _probe_output(codec_name="flac", sample_rate="96000", channels=2, bits_per_raw_sample="24")
    )
    monkeypatch.setattr("music_assistant.helpers.ffmpeg.AsyncProcess", proc)

    info = await probe_audio_stream("https://example.com/a.flac", ["-user_agent", "test"])

    assert info == FFMpegStreamInfo(
        codec=ContentType.FLAC, sample_rate=96000, bit_depth=24, channels=2
    )
    assert proc.args[0] == "ffprobe"
    read_args_start = proc.args.index(_URL_INPUT_READ_ARGS[0])
    read_args_end = read_args_start + len(_URL_INPUT_READ_ARGS)
    assert proc.args[read_args_start:read_args_end] == _URL_INPUT_READ_ARGS
    assert proc.args.index("-user_agent") < proc.args.index("-i")
    # the source's own user agent replaces ours
    assert _user_agents(proc.args) == ["test"]
    assert proc.args[-2:] == ["-i", "https://example.com/a.flac"]


async def test_probe_audio_stream_identifies_to_http_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe sends the same user agent as the decoder."""
    proc = _FakeProbeProcess(_probe_output(codec_name="flac", sample_rate="44100", channels=2))
    monkeypatch.setattr("music_assistant.helpers.ffmpeg.AsyncProcess", proc)

    await probe_audio_stream("https://example.com/a.flac")

    assert _user_agents(proc.args[: proc.args.index("-i")]) == [MASS_USER_AGENT]


@pytest.mark.parametrize("verify_ssl", [False, True])
async def test_probe_audio_stream_skips_tls_verify_on_request(
    monkeypatch: pytest.MonkeyPatch, verify_ssl: bool
) -> None:
    """The probe skips certificate verification when asked, like the decoder does."""
    proc = _FakeProbeProcess(_probe_output(codec_name="flac", sample_rate="44100", channels=2))
    monkeypatch.setattr("music_assistant.helpers.ffmpeg.AsyncProcess", proc)

    await probe_audio_stream("https://example.com/a.flac", verify_ssl=verify_ssl)

    assert _has_tls_verify_off(proc.args[: proc.args.index("-i")]) is not verify_ssl


async def test_probe_audio_stream_returns_nothing_on_a_failed_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source ffprobe can not open yields nothing instead of an error."""
    monkeypatch.setattr(
        "music_assistant.helpers.ffmpeg.AsyncProcess", _FakeProbeProcess(exit_code=1)
    )

    assert await probe_audio_stream("https://example.com/missing.flac") is None


async def test_probe_audio_stream_kills_ffprobe_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that never answers is given up on and its ffprobe killed."""
    proc = _FakeProbeProcess(hang=True)
    monkeypatch.setattr("music_assistant.helpers.ffmpeg.AsyncProcess", proc)

    assert await probe_audio_stream("https://example.com/stalled.flac", timeout=0.01) is None
    assert proc.killed


async def test_probe_audio_stream_kills_ffprobe_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller that goes away takes its ffprobe with it."""
    proc = _FakeProbeProcess(hang=True)
    monkeypatch.setattr("music_assistant.helpers.ffmpeg.AsyncProcess", proc)

    task = asyncio.create_task(probe_audio_stream("https://example.com/stalled.flac"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.killed


@pytest.fixture
def tagged_wav(tmp_path: Path) -> Path:
    """Return a 24-bit stereo WAV whose data chunk does not start on a whole frame."""
    source = tmp_path / "tagged.wav"
    # a title tag shifts the data chunk off a whole 24-bit stereo frame
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=1:sample_rate=48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s24le",
            "-metadata",
            "title=x",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    return source


async def test_probed_wav_is_not_decoded_as_raw_pcm(tagged_wav: Path) -> None:
    """A probed WAV keeps its container auto-detected, so its header never plays as audio."""
    audio_format = AudioFormat(content_type=ContentType.UNKNOWN)

    stream_info = await probe_audio_stream(str(tagged_wav))
    assert stream_info is not None
    apply_stream_info(audio_format, stream_info)

    assert audio_format.content_type == ContentType.UNKNOWN
    assert audio_format.codec_type == ContentType.PCM_S24LE
    assert (audio_format.sample_rate, audio_format.bit_depth) == (48000, 24)
    output_format = AudioFormat(
        content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24, channels=2
    )
    args = get_ffmpeg_args(audio_format, output_format, [], input_path=str(tagged_wav))
    input_args = args[: args.index("-i")]
    assert "-f" not in input_args
    assert input_args[input_args.index("-acodec") + 1] == "pcm_s24le"


def test_apply_stream_info_keeps_a_declared_content_type() -> None:
    """Detected values land in place, without replacing the container the provider set."""
    audio_format = AudioFormat(content_type=ContentType.MP4)

    apply_stream_info(
        audio_format,
        FFMpegStreamInfo(codec=ContentType.ALAC, sample_rate=48000, bit_depth=24, channels=1),
    )

    assert audio_format.content_type == ContentType.MP4
    assert audio_format.codec_type == ContentType.ALAC
    assert (audio_format.sample_rate, audio_format.bit_depth, audio_format.channels) == (
        48000,
        24,
        1,
    )


@pytest.mark.parametrize("estimated", [True, False])
async def test_log_reader_notes_a_duration_that_ffmpeg_only_estimated(estimated: bool) -> None:
    """The duration is flagged as an estimate when ffmpeg says it guessed it from the bitrate."""
    ffmpeg = FFMpeg(audio_input="-", input_format=_PCM_FORMAT, output_format=_PCM_FORMAT)

    async def fake_stderr() -> AsyncGenerator[str]:
        if estimated:
            yield "[mp3 @ 0x55d0c8a1b2c0] Estimating duration from bitrate, this may be inaccurate"
        yield "  Duration: 00:59:00.00, start: 0.000000, bitrate: 128 kb/s"

    ffmpeg.iter_stderr = fake_stderr  # type: ignore[method-assign]

    await ffmpeg._log_reader_task()

    assert ffmpeg.parsed_duration == 3540
    assert ffmpeg.duration_estimated is estimated


async def test_probe_audio_stream_asks_for_the_variant_and_the_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dolby Atmos is told apart by its profile, and a raw stream has the length of its file."""
    output = {
        "streams": [{"codec_name": "eac3", "profile": "Dolby Digital Plus + Dolby Atmos"}],
        "format": {"duration": "254.24"},
    }
    proc = _FakeProbeProcess(json.dumps(output).encode())
    monkeypatch.setattr("music_assistant.helpers.ffmpeg.AsyncProcess", proc)

    info = await probe_audio_stream("/music/atmos.ec3")

    entries = proc.args[proc.args.index("-show_entries") + 1]
    assert "profile" in entries
    assert entries.endswith(":format=duration")
    assert info is not None
    assert (info.profile, info.duration) == ("Dolby Digital Plus + Dolby Atmos", 254.24)


@pytest.mark.parametrize(
    ("profile", "spatial_format"),
    [
        ("Dolby Digital Plus + Dolby Atmos", SpatialFormat.DOLBY_ATMOS),
        ("Dolby TrueHD + Dolby Atmos", SpatialFormat.DOLBY_ATMOS),
        ("LC", None),
        (None, None),
    ],
)
def test_the_profile_tells_the_spatial_format(
    profile: str | None, spatial_format: SpatialFormat | None
) -> None:
    """Only a profile that carries Dolby Atmos has a spatial format."""
    assert spatial_format_from_profile(profile) is spatial_format


def test_mp4_without_a_codec_is_a_copy_of_the_source() -> None:
    """The compressed frames are copied: no encoder, and no filter that needs decoded audio."""
    copied = AudioFormat(content_type=ContentType.MP4, sample_rate=48000, channels=6)

    args = get_ffmpeg_args(copied, copied, [])

    assert args[args.index("-c:a") + 1] == "copy"
    assert args[args.index("-map") + 1] == "0:a:0"
    assert "-af" not in args
    assert "-filter_complex" not in args
    assert "-ac" not in args
    assert "-ar" not in args
