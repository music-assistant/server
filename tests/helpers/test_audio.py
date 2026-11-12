"""Tests for music_assistant.helpers.audio."""

from __future__ import annotations

import asyncio
import struct
import wave
from collections.abc import AsyncGenerator
from io import BytesIO
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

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
    get_output_format_key,
    parse_loudnorm,
    realtime_pcm_pacer,
    resolve_output_player_ids,
)
from music_assistant.helpers.ffmpeg import DEFAULT_MP3_BIT_RATE
from tests.common import MockProvider, attach_mock, mock_player_mass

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


def test_wav_content_length_counts_its_header() -> None:
    """A WAV stream is its samples behind a header of 44 bytes."""
    wav = AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24)
    pcm = AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24)

    assert calculate_content_length(wav, 10) == 44 + 10 * 48000 * 6
    assert calculate_content_length(pcm, 10) == 10 * 48000 * 6
    assert len(create_streaming_wave_header(wav)) == 44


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
    assert result == "file '/music/a.mp3'\nfile '/music/b.mp3'\n"


def test_build_concat_filelist_escapes_apostrophes() -> None:
    r"""
    A single quote in the path is escaped as '\'' for the concat demuxer.

    Regression test for multipart playback failing on paths such as
    "Amelia Bedelia's", where the demuxer truncated the path at the apostrophe.
    """
    path = "/audiobooks/Herman Parish - Young Amelia Bedelia's Audio Collection/01.mp3"
    result = build_concat_filelist([path])
    assert (
        result
        == "file '/audiobooks/Herman Parish - Young Amelia Bedelia'\\''s Audio Collection/01.mp3'\n"
    )
    # The original apostrophe must survive once the escaping is unwrapped.
    assert path in result.replace("'\\''", "'")


def test_build_concat_filelist_escapes_multiple_apostrophes() -> None:
    """Every apostrophe in a path is escaped, not just the first."""
    result = build_concat_filelist(["/x/it's a, b's & c's.mp3"])
    assert result == "file '/x/it'\\''s a, b'\\''s & c'\\''s.mp3'\n"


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
        "option tls_verify 0\n"
        "file 'http://example.com/b.mp3'\n"
        "option tls_verify 0\n"
        "file '/music/c.mp3'\n"
    )


# verbatim ffmpeg 7.1 output: the report is a block below the marker line, not inline
FFMPEG_LOUDNORM_OUTPUT = b"""[out#0/null @ 0x93b] Output stream
[Parsed_loudnorm_0 @ 0x93b41d440] \n{
\t"input_i" : "-17.86",
\t"input_tp" : "-1.89",
\t"input_lra" : "0.40",
\t"input_thresh" : "-27.86",
\t"output_i" : "-23.92",
\t"normalization_type" : "dynamic",
\t"target_offset" : "-0.08"
}
size=N/A time=00:00:03.20 bitrate=N/A speed=  86x
"""


def test_parse_loudnorm_reads_the_measurement_ffmpeg_actually_prints() -> None:
    """The integrated loudness is read from loudnorm's own JSON report block."""
    assert parse_loudnorm(FFMPEG_LOUDNORM_OUTPUT) == -17.86


def test_parse_loudnorm_accepts_a_decoded_string() -> None:
    """Callers that already decoded the output get the same measurement."""
    assert parse_loudnorm(FFMPEG_LOUDNORM_OUTPUT.decode()) == -17.86


def test_parse_loudnorm_without_a_report_returns_none() -> None:
    """Output from a run that never reached the filter carries no measurement."""
    assert parse_loudnorm(b"ffmpeg: Invalid data found when processing input") is None


def test_parse_loudnorm_with_a_truncated_report_returns_none() -> None:
    """A report cut off mid-object is not mistaken for a measurement."""
    assert parse_loudnorm(b'[Parsed_loudnorm_0 @ 0x1] \n{\n\t"input_i" : "-17.8') is None


def test_parse_loudnorm_with_a_broken_report_returns_none() -> None:
    """A report that is not valid JSON gives no measurement."""
    assert parse_loudnorm("[Parsed_loudnorm_0 @ 0x1] \n{ input_i: -9.0 }") is None


def test_parse_loudnorm_treats_digital_silence_as_no_measurement() -> None:
    """A silent clip reports -inf, which is the absence of a level, not a level."""
    silent = FFMPEG_LOUDNORM_OUTPUT.replace(b'"-17.86"', b'"-inf"')
    assert parse_loudnorm(silent) is None


def test_parse_loudnorm_reads_a_report_from_further_down_the_filter_chain() -> None:
    """The marker carries the filter's position, which is not zero behind another filter."""
    chained = FFMPEG_LOUDNORM_OUTPUT.replace(b"[Parsed_loudnorm_0 @", b"[Parsed_loudnorm_1 @")
    assert parse_loudnorm(chained) == -17.86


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
    start = loop.time()
    async for _ in realtime_pcm_pacer(_instant_producer(), pcm_format):
        pass
    elapsed = loop.time() - start

    # 1.0s of audio with a 0.5s burst allowance should take ~0.5s: clearly less
    # than realtime (burst granted) but still paced (not instant). Bounds are
    # deliberately wide to stay robust on loaded CI runners.
    assert 0.3 < elapsed < 0.9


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
    started = loop.time()
    handed_over = 0
    leads: list[float] = []
    silence_s = 0.0
    async for chunk in audio_source_head_start(_source(), _HEAD_START_FORMAT, 0.2):
        handed_over += len(chunk)
        leads.append(handed_over / _BYTES_PER_SECOND - (loop.time() - started))
        if not any(chunk):
            silence_s += len(chunk) / _BYTES_PER_SECOND

    # loose bounds for a loaded test runner: the lead never runs out, silence made up for it
    assert min(leads) > 0.05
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


def test_the_content_length_key_moves_with_the_encoder_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A measured content length must not outlive the encoder settings it was measured under.

    The cached value is a byte count announced to the player as Content-Length, so an
    entry from an older encoder leaves it waiting out a body that already ended.
    """
    fmt = AudioFormat(content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=2)
    before = get_output_format_key(fmt)
    monkeypatch.setattr(audio_helper, "OUTPUT_ENCODING_REVISION", 99)

    assert get_output_format_key(fmt) != before


_CD_QUALITY = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("pcm;codec=pcm;rate=48000;bitrate=24;channels=6", (48000, 24, 6)),
        ("pcm;codec=pcm;rate=96000", (96000, 16, 2)),
        ("pcm", (44100, 16, 2)),
    ],
    ids=["full", "rate_only", "bare"],
)
def test_parse_pcm_info(content_type: str, expected: tuple[int, int, int]) -> None:
    """Sample rate, bit depth and channels are read, missing ones fall back to CD quality."""
    assert audio_helper.parse_pcm_info(content_type) == expected


def test_pcm_slices_are_whole_frames_of_the_requested_length() -> None:
    """Audio is cut in frame-aligned slices of the requested length, with the rest at the end."""
    # 250 ms of 16-bit stereo plus half a frame
    audio = bytes(44100 // 4 * 4 + 2)

    slices = list(audio_helper.iter_pcm_slices(audio, _CD_QUALITY, target_duration_ms=100))

    assert [len(piece) for piece in slices] == [4410 * 4, 4410 * 4, 2205 * 4 + 2]
    assert b"".join(slices) == audio


def test_pcm_slices_of_nothing() -> None:
    """No audio gives no slices."""
    assert not list(audio_helper.iter_pcm_slices(b"", _CD_QUALITY))


@pytest.mark.parametrize(("size", "expected"), [(4000, 4000), (4003, 4000)])
def test_audio_is_cut_back_to_whole_frames(size: int, expected: int) -> None:
    """A partial frame at the end is dropped, whole frames are left alone."""
    assert len(audio_helper.align_audio_to_frame_boundary(bytes(size), _CD_QUALITY)) == expected


@pytest.mark.parametrize(
    ("samplerate", "channels", "bitspersample"), [(44100, 2, 16), (96000, 6, 24), (8000, 1, 8)]
)
def test_wave_header_is_read_back_by_a_wav_reader(
    samplerate: int, channels: int, bitspersample: int
) -> None:
    """A WAV reader takes the header's format, and the length announced matches the duration."""
    header = audio_helper.create_wave_header(samplerate, channels, bitspersample, duration=3)

    # byte rate and block align, which a WAV reader does not check
    assert struct.unpack("<LH", header[28:34]) == (
        samplerate * channels * bitspersample // 8,
        channels * bitspersample // 8,
    )
    with wave.open(BytesIO(header)) as wav:
        assert wav.getframerate() == samplerate
        assert wav.getnchannels() == channels
        assert wav.getsampwidth() == bitspersample // 8
        assert wav.getnframes() == samplerate * 3


def test_wave_header_without_duration_announces_a_long_stream() -> None:
    """Without a duration the header announces the longest audio it can hold."""
    header = audio_helper.create_wave_header()

    assert len(header) == 44
    assert struct.unpack("<L", header[40:44])[0] == 4254768000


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


def test_seek_in_parts_that_are_not_multi_part_paths_is_refused() -> None:
    """Plain paths are refused, a multi-part stream needs its parts with durations."""
    with pytest.raises(InvalidDataError):
        audio_helper.get_parts_from_position(["part1.mp3"], 0)  # type: ignore[list-item]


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
        (
            VolumeNormalizationMode.DYNAMIC,
            _stream(loudness=-9.0),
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
        "dynamic_chosen",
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


def test_normalization_off_for_the_queue_or_already_done_by_the_source() -> None:
    """A queue with normalization off gets none, a source that levels its own audio is left alone."""
    streamdetails = _stream(loudness=-9.0)
    preference = VolumeNormalizationMode.FALLBACK_DYNAMIC

    assert (
        audio_helper.get_normalization_mode(preference, False, streamdetails)
        == VolumeNormalizationMode.DISABLED
    )
    assert (
        audio_helper.get_normalization_mode(preference, True, streamdetails, source_normalized=True)
        == VolumeNormalizationMode.SOURCE
    )


_MP3_OUTPUT = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16)


class _FakeCache:
    """Cache stand-in holding entries by key, provider and category."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str, int], Any] = {}

    async def get(self, key: str, provider: str, category: int) -> Any:
        return self.entries.get((key, provider, category))

    async def set(self, key: str, data: Any, provider: str, category: int, **_kwargs: Any) -> None:
        self.entries[(key, provider, category)] = data


def _mass_with_cache() -> MusicAssistant:
    """Build a server stand-in with an in-memory cache."""
    return cast("MusicAssistant", SimpleNamespace(cache=_FakeCache()))


async def test_content_length_comes_from_an_earlier_full_play() -> None:
    """After a full play the measured size is used, exactly or scaled to another duration."""
    mass = _mass_with_cache()
    await audio_helper.store_content_length_in_cache(
        mass, "qobuz://track/1", _MP3_OUTPUT, content_size=9_000_000, seconds_streamed=300
    )

    assert await audio_helper.get_content_length(mass, "qobuz://track/1", _MP3_OUTPUT, 300) == (
        9_000_000
    )
    assert await audio_helper.get_content_length(mass, "qobuz://track/1", _MP3_OUTPUT, 150) == (
        4_500_000
    )


async def test_content_length_is_estimated_without_an_earlier_play() -> None:
    """Without a measurement the size is estimated from the format."""
    mass = _mass_with_cache()

    assert await audio_helper.get_content_length(
        mass, "qobuz://track/1", _MP3_OUTPUT, 300
    ) == audio_helper.calculate_content_length(_MP3_OUTPUT, 300)


@pytest.mark.parametrize(
    ("content_size", "seconds_streamed"), [(900_000, 5), (500, 300)], ids=["short", "tiny"]
)
async def test_an_unusable_measurement_is_not_remembered(
    content_size: int, seconds_streamed: float
) -> None:
    """A play under ten seconds or a near empty body is no measurement to keep."""
    mass = _mass_with_cache()

    await audio_helper.store_content_length_in_cache(
        mass, "qobuz://track/1", _MP3_OUTPUT, content_size, seconds_streamed
    )

    assert not cast("_FakeCache", mass.cache).entries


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
    ],
    ids=["aiff", "known_bit_rate"],
)
def test_content_length_of_one_second(fmt: AudioFormat, expected: int) -> None:
    """AIFF counts as raw audio, and a known bit rate gives the size directly."""
    assert audio_helper.calculate_content_length(fmt) == expected
