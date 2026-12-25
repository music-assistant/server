"""Tests for PCM, WAV, overlay and DSP in 5.1 and 7.1, with real FFmpeg where audio is claimed."""

from __future__ import annotations

import logging
import subprocess
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.dsp import (
    AudioChannel,
    BalanceFilter,
    ConvolutionFilter,
    CrossfeedFilter,
    ParametricEQBand,
    ParametricEQBandType,
    ParametricEQFilter,
    StereoWidthFilter,
)
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.file_stream import fits_in_file
from music_assistant.controllers.streams.smart_fades.fades import StandardCrossFade
from music_assistant.helpers.audio import (
    calculate_content_length,
    create_streaming_wave_header,
    decoded_channels,
    iter_whole_pcm_frames,
    wave_header_size,
)
from music_assistant.helpers.dsp import (
    RoomCorrectionStage,
    filter_to_ffmpeg_params,
    room_correction_params,
)
from music_assistant.helpers.ffmpeg import (
    get_ffmpeg_channel_args,
    get_ffmpeg_overlay_stream,
    get_ffmpeg_stream,
)
from music_assistant.helpers.process import AsyncProcess
from tests.controllers.streams.multi_channel_rig import (
    FOLDED_7_1,
    FOLDED_7_1_REAR,
    LEVEL,
    OTHER_TONES,
    RATE,
    TONES,
    assert_tones,
    channel_tones,
    decode,
    in_place,
    played_in,
    tone_pcm,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path


def _pcm_format(channels: int, content_type: ContentType = ContentType.PCM_F32LE) -> AudioFormat:
    return AudioFormat(
        content_type=content_type,
        sample_rate=RATE,
        bit_depth=16 if content_type == ContentType.PCM_S16LE else 32,
        channels=channels,
    )


async def _chunks(pcm: bytes, size: int = 65536) -> AsyncGenerator[bytes]:
    for start in range(0, len(pcm), size):
        yield pcm[start : start + size]


# -- the width of the decoded audio --


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "expected"),
    [
        # a stereo stream holds mono as mono and folds everything else to stereo
        (1, 2, 1),
        (2, 2, 2),
        (4, 2, 2),
        (6, 2, 2),
        (8, 2, 2),
        # a 5.1 stream: mono and stereo as they are, everything wider in 5.1
        (1, 6, 1),
        (2, 6, 2),
        (4, 6, 6),
        (5, 6, 6),
        (6, 6, 6),
        (8, 6, 6),
        # a 7.1 stream: 5.1 stays 5.1, only what is wider than that is 7.1
        (1, 8, 1),
        (2, 8, 2),
        (4, 8, 6),
        (6, 8, 6),
        (7, 8, 8),
        (8, 8, 8),
    ],
)
def test_audio_is_decoded_in_the_nearest_width_its_stream_takes(
    source_channels: int, stream_channels: int, expected: int
) -> None:
    """Audio is held in stereo, 5.1 or 7.1: never wider than its source or its stream need."""
    assert decoded_channels(source_channels, stream_channels) == expected
    assert decoded_channels(source_channels) == min(source_channels, 2)


# -- what FFmpeg makes of a source in a stream of another width --


@pytest.mark.parametrize("sample_type", [ContentType.PCM_F32LE, ContentType.PCM_S16LE])
@pytest.mark.parametrize("stream_channels", [2, 6, 8])
@pytest.mark.parametrize("source_channels", [1, 2, 6, 8])
async def test_a_source_keeps_its_channels_or_is_folded_without_clipping(
    source_channels: int, stream_channels: int, sample_type: ContentType
) -> None:
    """
    PCM of one width comes out of FFmpeg in another with every channel where it belongs.

    A narrower source keeps its level on its own channels, the surround pair of 5.1 on the
    side pair of 7.1. A wider one is folded at the same level in integers and in floats: in a
    5.1 stream the fronts, centre, LFE and side pair of 7.1 play 4.65 dB lower and each rear
    channel joins the surround channel of its side at -7.66 dB.
    """
    output_format = _pcm_format(stream_channels, sample_type)

    pcm = b"".join(
        [
            chunk
            async for chunk in get_ffmpeg_stream(
                _chunks(tone_pcm(source_channels)), _pcm_format(source_channels), output_format
            )
        ]
    )

    assert_tones(pcm, output_format, played_in(source_channels, stream_channels))


def _write_wav(path: Path, layout: str, channels: int) -> AudioFormat:
    """
    Write a WAV file with one tone per channel in a layout FFmpeg names, and return its format.

    :param path: The file to write.
    :param layout: FFmpeg's name of the layout, which the header of the file keeps.
    :param channels: The channel count of the layout.
    """
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "f32le",
            "-ar",
            str(RATE),
            "-channel_layout",
            layout,
            "-i",
            "-",
            "-c:a",
            "pcm_s24le",
            str(path),
        ],
        input=tone_pcm(channels),
        check=True,
        capture_output=True,
    )
    return AudioFormat(
        content_type=ContentType.WAV, sample_rate=RATE, bit_depth=24, channels=channels
    )


async def _converted(source: str | bytes, source_format: AudioFormat, channels: int) -> bytes:
    """
    Return a file or PCM as float PCM of a channel count, converted by FFmpeg.

    :param source: The path of a file, or PCM.
    :param source_format: The format of the source.
    :param channels: The channel count to convert to.
    """
    audio_input = source if isinstance(source, str) else _chunks(source)
    return b"".join(
        [
            chunk
            async for chunk in get_ffmpeg_stream(audio_input, source_format, _pcm_format(channels))
        ]
    )


@pytest.mark.parametrize(
    ("layout", "channels"),
    [("5.1", 6), ("5.1(side)", 6), ("quad", 4), ("quad(side)", 4)],
)
async def test_the_last_pair_of_a_file_plays_on_the_side_pair_of_7_1_whatever_its_name(
    tmp_path: Path, layout: str, channels: int
) -> None:
    """A file of up to six channels plays its surround pair on the side pair of 7.1."""
    source_format = _write_wav(tmp_path / "file.wav", layout, channels)

    pcm = await _converted(str(tmp_path / "file.wav"), source_format, 8)

    assert_tones(pcm, _pcm_format(8), played_in(channels, 8))


async def test_a_quad_file_plays_the_same_in_7_1_from_its_5_1_buffer_as_from_its_source(
    tmp_path: Path,
) -> None:
    """Four channels that are held in 5.1 first reach 7.1 as four channels converted at once."""
    source_format = _write_wav(tmp_path / "file.wav", "quad", 4)

    held = await _converted(str(tmp_path / "file.wav"), source_format, 6)
    pcm = await _converted(held, _pcm_format(6), 8)

    assert_tones(held, _pcm_format(6), played_in(4, 6))
    assert_tones(pcm, _pcm_format(8), played_in(4, 8))


async def test_a_7_1_file_is_folded_to_5_1_with_its_rear_pair_joining_its_side_pair(
    tmp_path: Path,
) -> None:
    """In 5.1 the side pair of a 7.1 file is the surround pair, and its rear pair joins it."""
    source_format = _write_wav(tmp_path / "file.wav", "7.1", 8)

    pcm = await _converted(str(tmp_path / "file.wav"), source_format, 6)

    assert_tones(pcm, _pcm_format(6), played_in(8, 6))


async def test_eight_channels_in_another_layout_are_folded_by_their_own_positions(
    tmp_path: Path,
) -> None:
    """A file with wide fronts in place of a side pair keeps its only pair as the surround pair."""
    # FL FR FC LFE BL BR and the wide front pair, which FFmpeg folds into the front pair
    source_format = _write_wav(tmp_path / "file.wav", "7.1(wide)", 8)

    pcm = await _converted(str(tmp_path / "file.wav"), source_format, 6)

    half = LEVEL / 2
    assert_tones(
        pcm,
        _pcm_format(6),
        [
            {TONES[0]: half, TONES[6]: half},
            {TONES[1]: half, TONES[7]: half},
            {TONES[2]: half},
            {TONES[3]: half},
            {TONES[4]: half},
            {TONES[5]: half},
        ],
    )


async def test_eight_channels_from_a_buffer_are_folded_as_7_1(tmp_path: Path) -> None:
    """Audio that is held in eight channels is 7.1 from there on, whatever layout its file had."""
    source_format = _write_wav(tmp_path / "file.wav", "7.1(wide)", 8)

    held = await _converted(str(tmp_path / "file.wav"), source_format, 8)
    pcm = await _converted(held, _pcm_format(8), 6)

    # the only pair of the file is the rear pair of the buffer, whose side pair is silent
    front = FOLDED_7_1
    rear = FOLDED_7_1_REAR
    assert_tones(
        pcm,
        _pcm_format(6),
        [
            {TONES[0]: front, TONES[6]: front},
            {TONES[1]: front, TONES[7]: front},
            {TONES[2]: front},
            {TONES[3]: front},
            {TONES[4]: rear},
            {TONES[5]: rear},
        ],
    )


@pytest.mark.parametrize(("layout", "channels"), [("4.0", 4), ("4.1", 5)])
async def test_a_single_back_centre_plays_on_both_side_speakers_of_7_1(
    tmp_path: Path, layout: str, channels: int
) -> None:
    """A back centre plays on the side pair of 7.1, from its 5.1 buffer as from its source."""
    # FL FR FC, an LFE in 4.1, and the back centre
    source_format = _write_wav(tmp_path / "file.wav", layout, channels)

    direct = await _converted(str(tmp_path / "file.wav"), source_format, 8)
    held = await _converted(str(tmp_path / "file.wav"), source_format, 6)
    pulled = await _converted(held, _pcm_format(6), 8)

    back_centre = {TONES[channels - 1]: LEVEL * 2**-0.5}
    fronts = [*in_place(channels - 1), *({} for _ in range(5 - channels))]
    expected = [*fronts, {}, {}, back_centre, back_centre]
    assert_tones(direct, _pcm_format(8), expected)
    assert_tones(pulled, _pcm_format(8), expected)


@pytest.mark.parametrize("channels", [3, 4, 5, 6, 7, 8])
def test_raw_pcm_of_more_than_two_channels_is_given_no_layout_name(channels: int) -> None:
    """FFmpeg reads the layout of raw PCM from its channel count: four channels are no quad."""
    assert get_ffmpeg_channel_args(_pcm_format(channels)) == ["-ac", str(channels)]


# -- WAV --

# the header of 48 kHz, 24 bit stereo without a length, byte for byte
PLAIN_STEREO_HEADER = bytes.fromhex(
    "52494646ffffffff57415645666d7420100000000100020080bb0000006504000600180064617461ffffffff"
)


def _wav(channels: int, bit_depth: int = 24) -> AudioFormat:
    return AudioFormat(
        content_type=ContentType.WAV, sample_rate=RATE, bit_depth=bit_depth, channels=channels
    )


def test_a_wav_of_one_or_two_channels_keeps_the_plain_header() -> None:
    """Mono and stereo WAV have the 44 byte header that every player reads."""
    assert create_streaming_wave_header(_wav(2)) == PLAIN_STEREO_HEADER
    mono = create_streaming_wave_header(_wav(1))
    assert len(mono) == wave_header_size(_wav(1)) == 44
    # format tag 1 is plain PCM
    assert int.from_bytes(mono[20:22], "little") == 1
    assert int.from_bytes(mono[22:24], "little") == 1
    assert calculate_content_length(_wav(2), 10) == 44 + 10 * RATE * 6


@pytest.mark.parametrize(("channels", "mask", "layout"), [(6, 0x3F, "5.1"), (8, 0x63F, "7.1")])
def test_a_wide_wav_names_its_layout(channels: int, mask: int, layout: str) -> None:
    """A WAV of more than two channels has the extensible header, which names its speakers."""
    header = create_streaming_wave_header(_wav(channels, 16))

    assert len(header) == wave_header_size(_wav(channels, 16)) == 68
    assert int.from_bytes(header[20:22], "little") == 0xFFFE
    assert int.from_bytes(header[22:24], "little") == channels
    assert int.from_bytes(header[40:44], "little") == mask
    assert calculate_content_length(_wav(channels, 16), 10) == 68 + 10 * RATE * 2 * channels
    # FFmpeg reads the layout back from it
    probe = subprocess.run(
        [  # noqa: S607
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=channels,channel_layout,sample_rate,bits_per_sample",
            "-of",
            "csv=p=0",
            "-",
        ],
        input=header + bytes(channels * 2 * RATE),
        check=True,
        capture_output=True,
    )
    assert probe.stdout.decode().strip() == f"{RATE},{channels},{layout},16"


@pytest.mark.parametrize("channels", [6, 8])
async def test_a_wide_wav_stream_holds_every_channel_in_place(channels: int) -> None:
    """A stream encoded as WAV in 5.1 or 7.1 decodes to the tones it was made of."""
    wav = b"".join(
        [
            chunk
            async for chunk in get_ffmpeg_stream(
                _chunks(tone_pcm(channels)), _pcm_format(channels), _wav(channels, 16)
            )
        ]
    )

    assert_tones(*decode(wav, channels), in_place(channels))


def test_a_wide_wav_file_holds_less_audio_for_its_longer_header() -> None:
    """The size a WAV header counts in 32 bits includes the longer header of a wide file."""
    frames = (0xFFFFFFFF - (68 - 8)) // 12

    assert fits_in_file(frames, _wav(6, 16))
    assert not fits_in_file(frames + 1, _wav(6, 16))
    # a stereo file holds what it held
    assert fits_in_file((0xFFFFFFFF - 36) // 4, _wav(2, 16))
    assert not fits_in_file((0xFFFFFFFF - 36) // 4 + 1, _wav(2, 16))


# -- whole frames --


async def test_a_frame_cut_by_a_read_joins_the_next_chunk() -> None:
    """A chunk never ends inside a frame: the cut part waits for the rest of its frame."""
    six = _pcm_format(6)
    audio = bytes(range(240))
    # 24 byte frames, cut after 20 bytes, then inside the frame after that
    reads = [audio[:20], audio[20:100], audio[100:240]]

    async def _reads() -> AsyncGenerator[bytes]:
        for read in reads:
            yield read

    chunks = [chunk async for chunk in iter_whole_pcm_frames(_reads(), six)]

    assert [len(chunk) for chunk in chunks] == [96, 144]
    assert b"".join(chunks) == audio


async def test_a_wide_chunk_of_whole_frames_is_passed_on_as_it_is() -> None:
    """Nothing is copied while the reads end on a frame."""
    six = _pcm_format(6)
    reads = [bytes(2400), bytes(4800)]

    async def _reads() -> AsyncGenerator[bytes]:
        for read in reads:
            yield read

    chunks = [chunk async for chunk in iter_whole_pcm_frames(_reads(), six)]

    assert len(chunks) == 2
    assert chunks[0] is reads[0]
    assert chunks[1] is reads[1]


@pytest.mark.parametrize("channels", [1, 2])
def test_audio_of_one_or_two_channels_is_read_as_it_comes(channels: int) -> None:
    """Mono and stereo audio keeps the reads it comes in, wherever they end."""

    async def _reads() -> AsyncGenerator[bytes]:
        yield bytes(64000)

    reads = _reads()

    assert iter_whole_pcm_frames(reads, _packed_format(channels)) is reads


def _packed_format(channels: int) -> AudioFormat:
    """Return the format of 24 bit PCM, whose frames no read of 64,000 bytes ends on."""
    return AudioFormat(
        content_type=ContentType.PCM_S24LE, sample_rate=RATE, bit_depth=24, channels=channels
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Return the reads the output of FFmpeg comes in: cut every 64,000 bytes, as a full pipe is."""
    made: list[bytes] = []
    read_any = AsyncProcess.iter_any

    async def _iter_any(self: AsyncProcess, _n: int = 0) -> AsyncGenerator[bytes]:
        output = b"".join([chunk async for chunk in read_any(self)])
        for start in range(0, len(output), 64000):
            made.append(output[start : start + 64000])
            yield made[-1]

    monkeypatch.setattr(AsyncProcess, "iter_any", _iter_any)
    return made


async def _read_from_ffmpeg(site: str, pcm_format: AudioFormat, overlay: Path) -> list[bytes]:
    """
    Return the chunks one of the places that read PCM from FFmpeg as it comes delivers.

    :param site: The place: the stream, the overlay mix or the crossfade.
    :param pcm_format: The format of the audio, in and out.
    :param overlay: An overlay file.
    """
    second = bytes(RATE * 3 * pcm_format.channels)
    if site == "stream":
        return [chunk async for chunk in get_ffmpeg_stream(_chunks(second), pcm_format, pcm_format)]
    if site == "overlay":
        return [
            chunk
            async for chunk in get_ffmpeg_overlay_stream(_chunks(second), str(overlay), pcm_format)
        ]
    fade = StandardCrossFade(logging.getLogger(), crossfade_duration=1)
    fade.build(len(second) * 2, len(second) * 2, pcm_format)
    return [chunk async for chunk in fade.apply(second * 2, second * 2, pcm_format)]


@pytest.mark.parametrize("site", ["stream", "overlay", "crossfade"])
@pytest.mark.parametrize("channels", [1, 2])
async def test_mono_and_stereo_pcm_is_delivered_in_the_reads_of_ffmpeg(
    reads: list[bytes], overlay_files: dict[int, Path], site: str, channels: int
) -> None:
    """24 bit mono and stereo audio is handed on in the very reads it came in, cut frames too."""
    pcm_format = _packed_format(channels)

    chunks = await _read_from_ffmpeg(site, pcm_format, overlay_files[2])

    assert len(reads) > 1
    assert any(len(read) % (3 * channels) for read in reads)
    # a crossfade also hands on the audio around its mix, which FFmpeg never held
    assert all(any(chunk is read for chunk in chunks) for read in reads)


@pytest.mark.parametrize("site", ["stream", "overlay", "crossfade"])
@pytest.mark.parametrize("channels", [6, 8])
async def test_wide_pcm_is_delivered_in_whole_frames_wherever_a_read_ends(
    reads: list[bytes], overlay_files: dict[int, Path], site: str, channels: int
) -> None:
    """24 bit audio in 5.1 and 7.1 is cut on whole frames where the reads of FFmpeg are not."""
    pcm_format = _packed_format(channels)
    frame_size = 3 * channels

    chunks = await _read_from_ffmpeg(site, pcm_format, overlay_files[2])

    assert any(len(read) % frame_size for read in reads)
    assert all(len(chunk) % frame_size == 0 for chunk in chunks)
    assert sum(map(len, chunks)) >= sum(map(len, reads))


@pytest.mark.parametrize("channels", [6, 8])
async def test_ffmpeg_delivers_wide_pcm_in_whole_frames(channels: int) -> None:
    """Every chunk of 5.1 and 7.1 PCM that FFmpeg delivers holds whole frames."""
    pcm_format = _pcm_format(channels)
    audio = tone_pcm(channels, 2)

    chunks = [
        chunk async for chunk in get_ffmpeg_stream(_chunks(audio, 8200), pcm_format, pcm_format)
    ]

    assert len(chunks) > 1
    assert all(len(chunk) % (4 * channels) == 0 for chunk in chunks)
    assert b"".join(chunks) == audio


@pytest.mark.parametrize("channels", [6, 8])
async def test_a_crossfade_delivers_wide_pcm_in_whole_frames(
    channels: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mix of a crossfade comes in whole frames, wherever a read from FFmpeg ends."""
    pcm_format = _pcm_format(channels)
    frame_size = 4 * channels
    outgoing = tone_pcm(channels, 4)
    incoming = tone_pcm(channels, 4, OTHER_TONES)
    read_any = AsyncProcess.iter_any
    # a read of this size ends inside a frame of six and of eight channels
    monkeypatch.setattr(AsyncProcess, "iter_any", lambda self, _n=0: read_any(self, 8200))
    fade = StandardCrossFade(logging.getLogger(), crossfade_duration=3)
    fade.build(len(outgoing), len(incoming), pcm_format)

    chunks = [chunk async for chunk in fade.apply(outgoing, incoming, pcm_format)]

    assert all(len(chunk) % frame_size == 0 for chunk in chunks)
    mix = b"".join(chunks)
    assert len(mix) == len(outgoing) + len(incoming) - 3 * RATE * frame_size
    # halfway the mix every channel holds its tone of both items
    assert [sorted(tones) for tones in channel_tones(mix, pcm_format, start=2.25)] == [
        sorted((TONES[channel], OTHER_TONES[channel])) for channel in range(channels)
    ]


# -- the audio overlay --


@pytest.fixture
def overlay_files(tmp_path: Path) -> dict[int, Path]:
    """Return a mono and a stereo overlay file, each with the tones of a stream of that width."""
    files = {}
    for channels in (1, 2):
        files[channels] = tmp_path / f"overlay{channels}.wav"
        subprocess.run(  # noqa: S603
            [  # noqa: S607
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "f32le",
                "-ar",
                str(RATE),
                "-ac",
                str(channels),
                "-i",
                "-",
                str(files[channels]),
            ],
            input=tone_pcm(channels, 2),
            check=True,
            capture_output=True,
        )
    return files


@pytest.mark.parametrize("overlay_channels", [1, 2])
@pytest.mark.parametrize("stream_channels", [2, 6, 8])
async def test_an_overlay_plays_on_the_front_pair(
    overlay_files: dict[int, Path], overlay_channels: int, stream_channels: int
) -> None:
    """An overlay plays on the front left and right speaker: a mono one on both, at its level."""
    pcm_format = _pcm_format(stream_channels)

    pcm = b"".join(
        [
            chunk
            async for chunk in get_ffmpeg_overlay_stream(
                _chunks(bytes(RATE * 4 * stream_channels)),
                str(overlay_files[overlay_channels]),
                pcm_format,
            )
        ]
    )

    assert len(pcm) == RATE * 4 * stream_channels
    assert_tones(pcm, pcm_format, played_in(overlay_channels, stream_channels))


# -- DSP --


async def _filtered(channels: int, filter_params: list[str]) -> bytes:
    pcm_format = _pcm_format(channels)
    return b"".join(
        [
            chunk
            async for chunk in get_ffmpeg_stream(
                _chunks(tone_pcm(channels)), pcm_format, pcm_format, filter_params=filter_params
            )
        ]
    )


@pytest.mark.parametrize("channels", [6, 8])
async def test_a_preamp_of_one_channel_leaves_the_other_channels_of_a_wide_stream(
    channels: int,
) -> None:
    """A preamp on the left channel of a 5.1 or 7.1 stream changes that channel only."""
    dsp_filter = ParametricEQFilter(
        enabled=True, preamp=0.0, per_channel_preamp={AudioChannel.FL: -6.0}, bands=[]
    )

    params = filter_to_ffmpeg_params(dsp_filter, _pcm_format(channels), ir_dir="", irs={})
    pcm = await _filtered(channels, [str(param) for param in params])

    expected = in_place(channels)
    expected[0] = {TONES[0]: LEVEL * 10 ** (-6 / 20)}
    assert_tones(pcm, _pcm_format(channels), expected)


@pytest.mark.parametrize("channels", [6, 8])
async def test_a_band_of_one_channel_leaves_the_other_channels_of_a_wide_stream(
    channels: int,
) -> None:
    """A band on the right channel of a 5.1 or 7.1 stream changes that channel only."""
    dsp_filter = ParametricEQFilter(
        enabled=True,
        preamp=0.0,
        bands=[
            ParametricEQBand(
                enabled=True,
                type=ParametricEQBandType.PEAK,
                frequency=TONES[1],
                gain=-12.0,
                q=1.0,
                channel=AudioChannel.FR,
            )
        ],
    )

    params = filter_to_ffmpeg_params(dsp_filter, _pcm_format(channels), ir_dir="", irs={})
    pcm = await _filtered(channels, [str(param) for param in params])

    expected = in_place(channels)
    expected[1] = {TONES[1]: LEVEL * 10 ** (-12 / 20)}
    assert_tones(pcm, _pcm_format(channels), expected)


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize(
    "dsp_filter",
    [
        BalanceFilter(enabled=True, balance=40),
        StereoWidthFilter(enabled=True, width=1.5),
        CrossfeedFilter(enabled=True),
        ConvolutionFilter(enabled=True, ir_id="abc123"),
    ],
    ids=lambda dsp_filter: type(dsp_filter).__name__,
)
def test_a_filter_made_for_stereo_is_skipped_on_a_wide_stream(
    dsp_filter: BalanceFilter | StereoWidthFilter | CrossfeedFilter | ConvolutionFilter,
    channels: int,
) -> None:
    """Balance, stereo width, crossfeed and convolution leave a 5.1 or 7.1 stream alone."""
    irs = {"abc123": {"sample_rate": RATE}}

    assert filter_to_ffmpeg_params(dsp_filter, _pcm_format(2), ir_dir="/irs", irs=irs) != []
    assert filter_to_ffmpeg_params(dsp_filter, _pcm_format(channels), ir_dir="/irs", irs=irs) == []


@pytest.mark.parametrize("stream_channels", [6, 8])
@pytest.mark.parametrize("correction_channels", [1, 2, 4])
def test_a_room_correction_is_skipped_on_a_wide_stream(
    correction_channels: int, stream_channels: int
) -> None:
    """A room correction, also one with the same taps for every channel, skips 5.1 and 7.1."""
    stage = RoomCorrectionStage(
        ir_path="/corrections/taps.wav",
        sample_rate=RATE,
        channels=correction_channels,
        delay=100,
        gain_db=0.0,
        virtual_bass=None,
    )

    assert room_correction_params(stage, _pcm_format(2)) != []
    assert room_correction_params(stage, _pcm_format(stream_channels)) == []
