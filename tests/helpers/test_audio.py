"""Tests for music_assistant.helpers.audio."""

from __future__ import annotations

import asyncio
import re
import struct
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from music_assistant_models.enums import ContentType, MediaType, VolumeNormalizationMode
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

from music_assistant.helpers import audio as audio_helper
from music_assistant.helpers.audio import (
    audio_source_head_start,
    build_concat_filelist,
    calculate_content_length,
    create_streaming_wave_header,
    get_measured_duration,
    get_mime_type,
    pcm_to_float,
    realtime_pcm_pacer,
    resolve_output_player_ids,
    store_measured_duration,
)
from music_assistant.helpers.ffmpeg import DEFAULT_MP3_BIT_RATE, get_ffmpeg_stream
from tests.common import MockProvider, attach_mock, mock_player_mass, virtual_loop_clock

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def test_resolve_output_player_ids_names_players_without_duplicates() -> None:
    """Output destinations name the player of a protocol, each player once."""
    mass = mock_player_mass()
    provider = MockProvider("test", mass=mass)
    attach_mock(provider, "leader-device", player_id="leader")
    attach_mock(provider, "child-device", player_id="child")

    result = resolve_output_player_ids(
        mass,
        ("leader", "leader", "child-device", "child", "missing", "missing"),
    )

    assert result == {"leader", "child", "missing"}


def test_mp3_content_length_uses_encoder_bitrate() -> None:
    """MP3 size estimation uses the bitrate configured for FFmpeg encoding."""
    seconds = 2
    assert calculate_content_length(
        AudioFormat(content_type=ContentType.MP3),
        seconds,
    ) == int(((DEFAULT_MP3_BIT_RATE * 1000) / 8) * seconds)


@pytest.mark.parametrize("data_size", [0, 12000, 2**32])
def test_known_wav_sizes_ignore_the_streaming_quirk(data_size: int) -> None:
    """A known size, even zero, always describes a file rather than an open-ended stream."""
    wav = AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24)
    header = create_streaming_wave_header(wav, data_size, zero_wav_data_size=True)

    assert int.from_bytes(header[4:8], "little") == min(data_size + 36, 0xFFFFFFFF)
    assert int.from_bytes(header[40:44], "little") == min(data_size, 0xFFFFFFFF)


def test_wav_content_length_counts_its_header() -> None:
    """A WAV stream is its samples behind a header of 44 bytes."""
    wav = AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24)
    pcm = AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24)

    assert calculate_content_length(wav, 10) == 44 + 10 * 48000 * 6
    assert calculate_content_length(pcm, 10) == 10 * 48000 * 6
    assert len(create_streaming_wave_header(wav)) == 44


@pytest.mark.parametrize(
    ("content_type", "mime_type"),
    [
        (ContentType.WAV, "audio/wav"),
        (ContentType.PCM_S24LE, "audio/pcm;codec=pcm;rate=96000;bitrate=24;channels=2"),
        (ContentType.FLAC, "audio/flac"),
        (ContentType.MP3, "audio/mpeg"),
    ],
)
def test_mime_type_of_a_stream_format(content_type: ContentType, mime_type: str) -> None:
    """A WAV stream is named without its format, raw PCM states it for the player."""
    fmt = AudioFormat(content_type=content_type, sample_rate=96000, bit_depth=24)

    assert get_mime_type(fmt.output_format_str) == mime_type


def test_uncompressed_length_of_a_duration_with_a_fraction_ends_on_a_frame() -> None:
    """A length with a fraction of a second never ends inside a frame."""
    pcm = AudioFormat(
        content_type=ContentType.from_bit_depth(16), sample_rate=44100, bit_depth=16, channels=2
    )
    assert calculate_content_length(pcm, 275.243) == int(44100 * 275.243) * 4
    assert calculate_content_length(pcm, 275.243) % 4 == 0


def test_build_concat_filelist_plain_paths() -> None:
    """Paths without special characters are wrapped verbatim, one per line."""
    result = build_concat_filelist(["/music/a.mp3", "/music/b.mp3"])
    assert result == (
        "file '/music/a.mp3'\n"
        "option ignore_chapters 1\n"
        "file '/music/b.mp3'\n"
        "option ignore_chapters 1\n"
    )


def test_build_concat_filelist_escapes_apostrophes() -> None:
    r"""
    A single quote in the path is escaped as '\'' for the concat demuxer.

    Regression test for multipart playback failing on paths such as
    "Amelia Bedelia's", where the demuxer truncated the path at the apostrophe.
    """
    path = "/audiobooks/Herman Parish - Young Amelia Bedelia's Audio Collection/01.mp3"
    result = build_concat_filelist([path])
    assert result == (
        "file '/audiobooks/Herman Parish - Young Amelia Bedelia'\\''s Audio Collection/01.mp3'\n"
        "option ignore_chapters 1\n"
    )
    # The original apostrophe must survive once the escaping is unwrapped.
    assert path in result.replace("'\\''", "'")


def test_build_concat_filelist_escapes_multiple_apostrophes() -> None:
    """Every apostrophe in a path is escaped, not just the first."""
    result = build_concat_filelist(["/x/it's a, b's & c's.mp3"])
    assert result == "file '/x/it'\\''s a, b'\\''s & c'\\''s.mp3'\noption ignore_chapters 1\n"


@pytest.mark.parametrize(
    "path",
    [
        "/music/a.mp3\nb.mp3",
        "/music/a.mp3\rb.mp3",
        "http://example.com/a.mp3\x00",
        "/music/a\x7f.mp3",
    ],
)
def test_build_concat_filelist_rejects_control_characters(path: str) -> None:
    """A path containing a control character is refused rather than written."""
    with pytest.raises(InvalidDataError):
        build_concat_filelist(["/music/ok.mp3", path])


def test_build_concat_filelist_skips_tls_verify_on_request() -> None:
    """With verify_ssl off, every http(s) part gets the directive, local paths do not."""
    result = build_concat_filelist(
        ["https://192.168.1.10/a.mp3", "http://example.com/b.mp3", "/music/c.mp3"],
        verify_ssl=False,
    )
    assert result == (
        "file 'https://192.168.1.10/a.mp3'\n"
        "option ignore_chapters 1\n"
        "option tls_verify 0\n"
        "file 'http://example.com/b.mp3'\n"
        "option ignore_chapters 1\n"
        "option tls_verify 0\n"
        "file '/music/c.mp3'\n"
        "option ignore_chapters 1\n"
    )


def test_build_concat_filelist_skips_embedded_chapters() -> None:
    """Every part skips its embedded chapters, which the stream never uses."""
    paths = ["/audiobooks/book/part-1.m4b", "https://example.com/part-2.m4b"]
    lines = build_concat_filelist(paths).splitlines()
    assert lines == [
        "file '/audiobooks/book/part-1.m4b'",
        "option ignore_chapters 1",
        "file 'https://example.com/part-2.m4b'",
        "option ignore_chapters 1",
    ]


def test_build_concat_filelist_starts_the_first_part_at_the_inpoint() -> None:
    """Only the first part starts at the in point; the parts after it play from their start."""
    paths = ["https://example.com/part-1.m4b", "https://example.com/part-2.m4b"]
    lines = build_concat_filelist(paths, inpoint=200).splitlines()
    assert lines == [
        "file 'https://example.com/part-1.m4b'",
        "inpoint 200",
        "option ignore_chapters 1",
        "file 'https://example.com/part-2.m4b'",
        "option ignore_chapters 1",
    ]


def test_no_code_builds_a_loudnorm_filter() -> None:
    """Reject FFmpeg's loudnorm filter, not the Python package pyloudnorm."""
    package = Path(audio_helper.__file__).parents[1]
    offenders = [
        str(path.relative_to(package))
        for path in sorted(package.rglob("*.py"))
        if re.search(r"\bloudnorm\b", path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.mark.asyncio
async def test_realtime_pcm_pacer_grants_bounded_initial_burst() -> None:
    """The pacer lets a bounded head start through unpaced, then enforces realtime."""
    # tiny format keeps the test fast: 16000 B/s, so 1s of audio is 16000 bytes
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        sample_rate=8000,
        bit_depth=16,
        channels=1,
    )

    async def _instant_producer() -> AsyncGenerator[bytes]:
        for _ in range(10):
            yield b"\x00" * 1600  # 0.1s of audio per chunk, produced instantly

    loop = asyncio.get_running_loop()
    with virtual_loop_clock():
        start = loop.time()
        async for _ in realtime_pcm_pacer(_instant_producer(), pcm_format, initial_burst_s=0.5):
            pass
        elapsed = loop.time() - start

    # 1.0s of audio with a 0.5s burst allowance takes 0.5s: less than realtime
    # (burst granted) but still paced (not instant)
    assert elapsed == pytest.approx(0.5)


@pytest.mark.parametrize("content_type", [ContentType.PCM_S16LE, ContentType.MP3])
@pytest.mark.asyncio
async def test_realtime_pcm_pacer_closes_its_source_when_it_is_closed(
    content_type: ContentType,
) -> None:
    """A closed pacer closes the stream it reads at once, also one it only passes through."""
    closed: list[bool] = []

    async def _source() -> AsyncGenerator[bytes]:
        try:
            while True:
                yield b"\x00" * 1600
        finally:
            closed.append(True)

    pcm_format = AudioFormat(content_type=content_type, sample_rate=8000, bit_depth=16, channels=1)
    pacer = realtime_pcm_pacer(_source(), pcm_format, initial_burst_s=0.5)

    assert await anext(pacer)
    await pacer.aclose()

    assert closed == [True]


# 8 kHz 16 bit mono: 16000 bytes a second, in frames of 2 bytes
_HEAD_START_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16, channels=1
)
_BYTES_PER_SECOND = 16000


def _silence(seconds: float) -> bytes:
    """Return the given seconds of silence in the head start test format."""
    return bytes(int(seconds * _BYTES_PER_SECOND))


def _audio(seconds: float) -> bytes:
    """Return the given seconds of audio (no silence) in the head start test format."""
    return b"\x01" * int(seconds * _BYTES_PER_SECOND)


async def test_a_head_start_opens_the_stream_with_silence() -> None:
    """The stream starts with the head start in silence, then the audio of the source."""

    async def _source() -> AsyncGenerator[bytes]:
        for _ in range(3):
            yield _audio(0.05)

    out = [chunk async for chunk in audio_source_head_start(_source(), _HEAD_START_FORMAT, 0.2)]

    assert out == [_silence(0.2), _audio(0.05), _audio(0.05), _audio(0.05)]


async def test_a_gap_in_the_source_is_topped_up_with_silence() -> None:
    """A source that stays silent longer than its lead gets silence until it plays again."""

    async def _source() -> AsyncGenerator[bytes]:
        yield _audio(0.05)
        await asyncio.sleep(0.5)
        yield _audio(0.05)

    out = [chunk async for chunk in audio_source_head_start(_source(), _HEAD_START_FORMAT, 0.2)]

    assert out[:2] == [_silence(0.2), _audio(0.05)]
    assert out[-1] == _audio(0.05)
    top_ups = out[2:-1]
    assert top_ups
    assert all(not any(chunk) and len(chunk) % 2 == 0 for chunk in top_ups)
    # each comes once the lead fell under half the head start, and brings it back up
    assert sum(len(chunk) for chunk in top_ups) / _BYTES_PER_SECOND >= 0.3


async def test_a_source_slower_than_real_time_is_kept_ahead_with_silence() -> None:
    """The lead a slow source loses is made up with silence before it runs out."""

    async def _source() -> AsyncGenerator[bytes]:
        # half the speed of real time
        for _ in range(8):
            await asyncio.sleep(0.1)
            yield _audio(0.05)

    loop = asyncio.get_running_loop()
    handed_over = 0
    leads: list[float] = []
    silence_s = 0.0
    with virtual_loop_clock():
        started = loop.time()
        async for chunk in audio_source_head_start(_source(), _HEAD_START_FORMAT, 0.2):
            handed_over += len(chunk)
            leads.append(handed_over / _BYTES_PER_SECOND - (loop.time() - started))
            if not any(chunk):
                silence_s += len(chunk) / _BYTES_PER_SECOND

    # the lead never falls under half the head start
    assert min(leads) >= 0.2 / 2
    assert silence_s >= 0.2 + 0.2


async def test_silence_never_lands_inside_a_frame() -> None:
    """The part of a chunk short of a whole frame waits for the rest of that frame."""

    async def _source() -> AsyncGenerator[bytes]:
        yield b"\x01\x02\x03"
        await asyncio.sleep(0.2)
        yield b"\x04"

    out = [chunk async for chunk in audio_source_head_start(_source(), _HEAD_START_FORMAT, 0.2)]

    assert all(len(chunk) % 2 == 0 for chunk in out)
    assert [chunk for chunk in out if any(chunk)] == [b"\x01\x02", b"\x03\x04"]
    assert out.index(b"\x03\x04") > out.index(b"\x01\x02") + 1


@pytest.mark.parametrize(
    ("pcm_format", "head_start"),
    [
        (_HEAD_START_FORMAT, 0),
        (AudioFormat(content_type=ContentType.MP3, sample_rate=8000, bit_depth=16), 0.2),
    ],
    ids=["no_head_start", "not_pcm"],
)
async def test_without_a_head_start_the_stream_is_left_as_it_comes(
    pcm_format: AudioFormat, head_start: float
) -> None:
    """No silence goes in, and no chunk is cut to frames."""
    chunks = [b"\x01\x02\x03", b"\x04", b"\x05\x06"]

    async def _source() -> AsyncGenerator[bytes]:
        for chunk in chunks:
            yield chunk

    out = [chunk async for chunk in audio_source_head_start(_source(), pcm_format, head_start)]

    assert out == chunks


async def test_an_error_of_the_source_reaches_the_stream_consumer() -> None:
    """A failing source fails the stream instead of ending it in silence."""

    async def _source() -> AsyncGenerator[bytes]:
        yield _audio(0.05)
        raise RuntimeError("source failed")

    stream = audio_source_head_start(_source(), _HEAD_START_FORMAT, 0.2)
    assert await anext(stream) == _silence(0.2)
    assert await anext(stream) == _audio(0.05)
    with pytest.raises(RuntimeError, match="source failed"):
        await anext(stream)


@pytest.mark.asyncio
async def test_realtime_pcm_pacer_holds_after_the_burst_until_its_start_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a later start time the head start passes at once and the rest waits for it."""
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        sample_rate=8000,
        bit_depth=16,
        channels=1,
    )

    async def _instant_producer() -> AsyncGenerator[bytes]:
        for _ in range(4):
            yield b"\x00" * 1600  # 0.1s of audio per chunk, produced instantly

    received = 0
    # the chunks received when the pacer waits, and how long it waits
    waits: list[tuple[int, float]] = []

    async def _sleep(delay: float) -> None:
        waits.append((received, delay))

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    start_time = asyncio.get_running_loop().time() + 1000
    async for _ in realtime_pcm_pacer(
        _instant_producer(), pcm_format, initial_burst_s=0.2, start_time=start_time
    ):
        received += 1

    # the chunk that crosses the burst passes before the pacer waits, for its start time
    assert waits[0][0] == 3
    assert waits[0][1] > 999


@pytest.mark.asyncio
async def test_realtime_pcm_pacer_makes_up_a_stall_no_faster_than_its_catchup() -> None:
    """Output that fell behind after a slow read passes at the catch-up speed, not at once."""
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        sample_rate=8000,
        bit_depth=16,
        channels=1,
    )

    async def _instant_producer() -> AsyncGenerator[bytes]:
        for _ in range(20):
            yield b"\x00" * 1600  # 0.1s of audio per chunk, produced instantly

    loop = asyncio.get_running_loop()
    paced = realtime_pcm_pacer(_instant_producer(), pcm_format, initial_burst_s=0, catchup=2)
    await anext(paced)
    await asyncio.sleep(0.6)
    resumed = loop.time()
    for _ in range(6):
        await anext(paced)
    await paced.aclose()

    # 0.5s behind, the six chunks take about 0.25s at 2x instead of passing at once
    assert loop.time() - resumed > 0.15


_CD_QUALITY = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)


def test_pcm_slices_are_whole_frames_of_the_requested_length() -> None:
    """Audio is cut in frame-aligned slices of the requested length, with the rest at the end."""
    # 250 ms of 16-bit stereo plus half a frame
    audio = bytes(44100 // 4 * 4 + 2)

    slices = list(audio_helper.iter_pcm_slices(audio, _CD_QUALITY, target_duration_ms=100))

    assert [len(piece) for piece in slices] == [4410 * 4, 4410 * 4, 2205 * 4 + 2]
    assert b"".join(slices) == audio


@pytest.mark.parametrize(("size", "expected"), [(4000, 4000), (4003, 4000)])
def test_audio_is_cut_back_to_whole_frames(size: int, expected: int) -> None:
    """A partial frame at the end is dropped, whole frames are left alone."""
    assert len(audio_helper.align_audio_to_frame_boundary(bytes(size), _CD_QUALITY)) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            '#EXTINF:-1 title="Solid Rock" artist="Goanna",',
            {"title": "Solid Rock", "artist": "Goanna"},
        ),
        ("#EXTINF:10.0,Goanna - Solid Rock", {"title": "Goanna - Solid Rock"}),
        ("#EXTINF:10.0,", {}),
        ("#EXTINF:10.0", {}),
    ],
    ids=["key_value", "plain_title", "empty_title", "no_title"],
)
def test_parse_extinf_metadata(line: str, expected: dict[str, str]) -> None:
    """Stream titles are read from key="value" pairs, or from the plain title after the comma."""
    assert audio_helper.parse_extinf_metadata(line) == expected


_CHAPTERS = [
    MultiPartPath(path="part1.mp3", duration=600),
    MultiPartPath(path="part2.mp3", duration=600),
    MultiPartPath(path="part3.mp3", duration=600),
]


@pytest.mark.parametrize(
    ("seek_position", "first_part", "position"),
    [
        (0, "part1.mp3", 0),
        (600, "part2.mp3", 0),
        (700, "part2.mp3", 100),
        (1199, "part3.mp3", 0),
        (1799, "part3.mp3", 599),
    ],
    ids=["start", "start_of_a_part", "inside_a_part", "end_of_a_part", "end_of_the_last_part"],
)
def test_seek_into_a_multi_part_stream(seek_position: int, first_part: str, position: int) -> None:
    """A seek starts at the part holding the position, and moves on when it lands at a part's end."""
    parts, seek = audio_helper.get_parts_from_position(_CHAPTERS, seek_position)

    assert parts[0].path == first_part
    assert parts[-1].path == "part3.mp3"
    assert seek == position


def test_seek_without_part_durations_keeps_every_part() -> None:
    """Parts without a duration cannot be skipped, so the seek is left to the player."""
    parts = [MultiPartPath(path="part1.mp3"), MultiPartPath(path="part2.mp3")]

    assert audio_helper.get_parts_from_position(parts, 700) == (parts, 700)


def test_seek_past_the_end_is_an_error() -> None:
    """A position after the last part is refused."""
    with pytest.raises(IndexError):
        audio_helper.get_parts_from_position(_CHAPTERS, 2000)


def _stream(
    media_type: MediaType = MediaType.TRACK,
    loudness: float | None = None,
    target_loudness: float | None = -17.0,
) -> StreamDetails:
    """Build streamdetails with the given loudness measurement and target."""
    return StreamDetails(
        provider="test",
        item_id="1",
        audio_format=_CD_QUALITY,
        media_type=media_type,
        loudness=loudness,
        target_loudness=target_loudness,
    )


@pytest.mark.parametrize(
    ("preference", "streamdetails", "expected"),
    [
        (VolumeNormalizationMode.FALLBACK_DYNAMIC, _stream(), VolumeNormalizationMode.DYNAMIC),
        (VolumeNormalizationMode.MEASUREMENT_ONLY, _stream(), VolumeNormalizationMode.DISABLED),
        (
            VolumeNormalizationMode.FALLBACK_FIXED_GAIN,
            _stream(),
            VolumeNormalizationMode.FIXED_GAIN,
        ),
        (
            VolumeNormalizationMode.FALLBACK_DYNAMIC,
            _stream(loudness=-9.0),
            VolumeNormalizationMode.MEASUREMENT_ONLY,
        ),
        # a stored Dynamic preference is Automatic: a measurement is used where there is one
        (
            VolumeNormalizationMode.DYNAMIC,
            _stream(loudness=-9.0),
            VolumeNormalizationMode.MEASUREMENT_ONLY,
        ),
        (
            VolumeNormalizationMode.DYNAMIC,
            _stream(),
            VolumeNormalizationMode.DYNAMIC,
        ),
        (
            VolumeNormalizationMode.FALLBACK_DYNAMIC,
            _stream(media_type=MediaType.SOUND_EFFECT, loudness=-9.0),
            VolumeNormalizationMode.DISABLED,
        ),
        (
            VolumeNormalizationMode.FALLBACK_DYNAMIC,
            _stream(media_type=MediaType.AUDIO_SOURCE, loudness=-9.0),
            VolumeNormalizationMode.DISABLED,
        ),
        (
            VolumeNormalizationMode.FALLBACK_DYNAMIC,
            _stream(loudness=-9.0, target_loudness=None),
            VolumeNormalizationMode.DISABLED,
        ),
    ],
    ids=[
        "no_measurement_dynamic_fallback",
        "no_measurement_measurement_only",
        "no_measurement_fixed_gain_fallback",
        "measured",
        "dynamic_chosen_measured",
        "dynamic_chosen_no_measurement",
        "sound_effect",
        "live_source",
        "no_target",
    ],
)
def test_normalization_mode(
    preference: VolumeNormalizationMode,
    streamdetails: StreamDetails,
    expected: VolumeNormalizationMode,
) -> None:
    """The mode follows the preference, the measurement and the kind of stream."""
    assert audio_helper.get_normalization_mode(preference, True, streamdetails) == expected


_AUTOMATIC = VolumeNormalizationMode.FALLBACK_DYNAMIC
_MEASURED = VolumeNormalizationMode.MEASUREMENT_ONLY
_FALLBACK_FIXED = VolumeNormalizationMode.FALLBACK_FIXED_GAIN


@pytest.mark.parametrize(
    ("preference", "loudness", "loudness_album", "expected"),
    [
        # the album's value is the measurement, also for a track without one of its own
        pytest.param(_AUTOMATIC, None, -9.0, _MEASURED, id="automatic, album known"),
        pytest.param(_AUTOMATIC, -12.0, -9.0, _MEASURED, id="automatic, both known"),
        pytest.param(
            VolumeNormalizationMode.DYNAMIC, None, -9.0, _MEASURED, id="stored dynamic, album known"
        ),
        pytest.param(_MEASURED, None, -9.0, _MEASURED, id="measured, album known"),
        pytest.param(_FALLBACK_FIXED, None, -9.0, _MEASURED, id="fallback fixed, album known"),
        pytest.param(
            VolumeNormalizationMode.DISABLED,
            -12.0,
            -9.0,
            VolumeNormalizationMode.DISABLED,
            id="disabled, album known",
        ),
        pytest.param(
            VolumeNormalizationMode.FIXED_GAIN,
            -12.0,
            -9.0,
            VolumeNormalizationMode.FIXED_GAIN,
            id="fixed, album known",
        ),
        # until the album has a value, every method treats all of its tracks alike, also one with
        # a value of its own
        pytest.param(
            _AUTOMATIC, -12.0, None, VolumeNormalizationMode.DYNAMIC, id="automatic, track known"
        ),
        pytest.param(
            _AUTOMATIC, None, None, VolumeNormalizationMode.DYNAMIC, id="automatic, none known"
        ),
        pytest.param(
            VolumeNormalizationMode.DYNAMIC,
            -12.0,
            None,
            VolumeNormalizationMode.DYNAMIC,
            id="stored dynamic, track known",
        ),
        pytest.param(
            _MEASURED, -12.0, None, VolumeNormalizationMode.DISABLED, id="measured, track known"
        ),
        pytest.param(
            _MEASURED, None, None, VolumeNormalizationMode.DISABLED, id="measured, none known"
        ),
        pytest.param(
            _FALLBACK_FIXED,
            -12.0,
            None,
            VolumeNormalizationMode.FIXED_GAIN,
            id="fallback fixed, track known",
        ),
        pytest.param(
            _FALLBACK_FIXED,
            None,
            None,
            VolumeNormalizationMode.FIXED_GAIN,
            id="fallback fixed, none known",
        ),
        pytest.param(
            VolumeNormalizationMode.DISABLED,
            None,
            None,
            VolumeNormalizationMode.DISABLED,
            id="disabled, none known",
        ),
        pytest.param(
            VolumeNormalizationMode.FIXED_GAIN,
            None,
            None,
            VolumeNormalizationMode.FIXED_GAIN,
            id="fixed, none known",
        ),
    ],
)
def test_normalization_mode_of_a_track_played_as_part_of_an_album(
    preference: VolumeNormalizationMode,
    loudness: float | None,
    loudness_album: float | None,
    expected: VolumeNormalizationMode,
) -> None:
    """A track that plays as part of an album counts the album's loudness as its measurement."""
    streamdetails = _stream(loudness=loudness)
    streamdetails.loudness_album = loudness_album
    streamdetails.prefer_album_loudness = True

    assert audio_helper.get_normalization_mode(preference, True, streamdetails) == expected


@pytest.mark.parametrize(
    ("preference", "loudness", "expected"),
    [
        pytest.param(_MEASURED, None, VolumeNormalizationMode.DISABLED, id="measured, none known"),
        pytest.param(_MEASURED, -12.0, _MEASURED, id="measured, track known"),
        pytest.param(_AUTOMATIC, None, VolumeNormalizationMode.DYNAMIC, id="automatic"),
        pytest.param(
            _FALLBACK_FIXED, None, VolumeNormalizationMode.FIXED_GAIN, id="fallback fixed"
        ),
    ],
)
def test_normalization_mode_of_a_track_played_on_its_own_ignores_its_album(
    preference: VolumeNormalizationMode, loudness: float | None, expected: VolumeNormalizationMode
) -> None:
    """A track that plays on its own goes by its own value, whatever its album's is."""
    streamdetails = _stream(loudness=loudness)
    streamdetails.loudness_album = -9.0

    assert audio_helper.get_normalization_mode(preference, True, streamdetails) == expected


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [
        (AudioFormat(content_type=ContentType.AIFF, sample_rate=44100, bit_depth=16), 176400),
        (
            AudioFormat(
                content_type=ContentType.AAC, sample_rate=44100, bit_depth=16, bit_rate=128
            ),
            16000,
        ),
        # empirical FLAC ratio of 74.7 % of the PCM size
        (AudioFormat(content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16), 131770),
    ],
    ids=["aiff", "known_bit_rate", "flac"],
)
def test_content_length_of_one_second(fmt: AudioFormat, expected: int) -> None:
    """AIFF counts as raw audio, a known bit rate gives the size directly, FLAC is estimated."""
    assert audio_helper.calculate_content_length(fmt) == expected


@pytest.mark.parametrize(
    ("content_type", "sample_size"),
    [(ContentType.PCM_S16LE, 2), (ContentType.PCM_S24LE, 3), (ContentType.PCM_S32LE, 4)],
)
async def test_integer_pcm_becomes_the_floats_ffmpeg_makes(
    content_type: ContentType, sample_size: int
) -> None:
    """Each sample is the one ffmpeg makes of it, also at both ends of the scale."""
    extremes = b"\x00" * (sample_size - 1) + b"\x80" + b"\xff" * (sample_size - 1) + b"\x7f"
    pcm = extremes + bytes(i * i // 7 % 256 for i in range(4800 * sample_size))

    async def _source() -> AsyncGenerator[bytes]:
        yield pcm

    converted = get_ffmpeg_stream(
        audio_input=_source(),
        input_format=AudioFormat(content_type=content_type, bit_depth=sample_size * 8),
        output_format=AudioFormat(content_type=ContentType.PCM_F32LE, bit_depth=32),
    )
    assert pcm_to_float(pcm, content_type).tobytes() == b"".join(
        [chunk async for chunk in converted]
    )


def test_floating_point_pcm_becomes_a_writable_copy() -> None:
    """The samples can be changed without changing the audio they come from."""
    pcm = struct.pack("<2f", 0.5, -1.0)
    samples = pcm_to_float(pcm, ContentType.PCM_F32LE)
    samples *= 0.5
    assert samples.tolist() == [0.25, -0.5]
    assert pcm == struct.pack("<2f", 0.5, -1.0)


def test_only_pcm_becomes_floats() -> None:
    """Audio in another encoding is refused rather than read as samples."""
    with pytest.raises(ValueError, match="No PCM samples"):
        pcm_to_float(bytes(8), ContentType.FLAC)


async def test_a_measured_duration_is_written_only_when_it_changes(mass: MusicAssistant) -> None:
    """A track that plays every day costs one write, until its audio has another length."""
    uri = "test_provider://track/track-1"
    assert await get_measured_duration(mass, uri) is None

    with patch.object(mass.cache, "set", wraps=mass.cache.set) as cache_set:
        await store_measured_duration(mass, uri, 215.487)
        await store_measured_duration(mass, uri, 215.487)
        assert cache_set.await_count == 1
        assert await get_measured_duration(mass, uri) == 215.487

        await store_measured_duration(mass, uri, 215.52)
        assert cache_set.await_count == 2
    assert await get_measured_duration(mass, uri) == 215.52
