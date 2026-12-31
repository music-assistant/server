"""
Tests for the size a stream without a length declares, and for such a stream as a part of a file.

A player that needs a length gets one on a stream that has none. A player that asks for the
start of such a stream as a part of a file (a Range request that names both ends) gets that
part, of a file of a size a reader of files can count: a stream of its own, cut to the bytes
asked for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.constants import DECLARED_STREAM_LENGTH_SECONDS
from music_assistant.controllers.streams.declared_length import (
    MAX_FILE_SIZE_BYTES,
    StreamPart,
    asked_stream_part,
    declared_stream_size,
    declared_wav_data_size,
)
from music_assistant.helpers.audio import create_streaming_wave_header, get_bit_rate
from music_assistant.models.player_protocol import PlaybackQuirk

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from aiohttp import web

# audio in which every place differs from the places around it
AUDIO = bytes(place % 251 for place in range(200_000))
MP3_FORMAT = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16, channels=2)
# twelve hours of MP3 at 320 kbps
MP3_DECLARED_SIZE = 1_728_000_000
HEADERS = {"Content-Type": "audio/mpeg", "icy-name": "Station"}


def _player(*, asks_parts: bool = True) -> MagicMock:
    """
    Return the protocol of a player.

    :param asks_parts: Whether a player of the protocol needs a part of a file as its answer.
    """
    return MagicMock(
        playback_quirks={PlaybackQuirk.REQUIRES_CONTENT_RANGE} if asks_parts else set()
    )


def _request(byte_range: str | None, fmt: str = "mp3", method: str = "GET") -> web.Request:
    """
    Return a request for a stream.

    :param byte_range: The value of the Range header, if the request has one.
    :param fmt: The format the url of the stream names.
    :param method: The method of the request.
    """
    return make_mocked_request(
        method,
        f"/source/session/player/renderer.{fmt}",
        headers={"Range": byte_range} if byte_range else None,
        match_info={"fmt": fmt},
    )


class _Audio:
    """A stream, which tells whether it was closed."""

    def __init__(self, length: int = len(AUDIO), chunk_size: int = 700) -> None:
        """
        Initialize the stream.

        :param length: The bytes after which the stream ends.
        :param chunk_size: The size of its chunks.
        """
        self.closed = False
        self._length = length
        self._chunk_size = chunk_size

    async def read(self) -> AsyncGenerator[bytes]:
        """Yield the audio in chunks."""
        try:
            for start in range(0, self._length, self._chunk_size):
                yield AUDIO[start : min(start + self._chunk_size, self._length)]
        finally:
            self.closed = True


@pytest.mark.parametrize(
    ("content_type", "sample_rate", "bit_depth", "size"),
    [
        (ContentType.MP3, 44100, 16, MP3_DECLARED_SIZE),
        (ContentType.WAV, 44100, 16, 44 + 12 * 3600 * 176_400),
        (ContentType.WAV, 96000, 24, 44 + 12 * 3600 * 576_000),
    ],
    ids=["mp3", "wav", "wav_at_a_high_rate"],
)
def test_a_stream_without_a_length_declares_twelve_hours(
    content_type: ContentType, sample_rate: int, bit_depth: int, size: int
) -> None:
    """A player that needs a length is told twelve hours of audio, whatever bytes that takes."""
    output_format = AudioFormat(
        content_type=content_type, sample_rate=sample_rate, bit_depth=bit_depth, channels=2
    )

    assert DECLARED_STREAM_LENGTH_SECONDS == 12 * 3600
    assert declared_stream_size(output_format) == size


@pytest.mark.parametrize(
    ("content_type", "sample_rate", "bit_depth", "header", "second", "seconds"),
    [
        (ContentType.MP3, 44100, 16, 0, 40_000, 12 * 3600),
        (ContentType.WAV, 44100, 16, 44, 176_400, 12_170),
        (ContentType.WAV, 96000, 24, 44, 576_000, 3_727),
    ],
    ids=["mp3", "wav", "wav_at_a_high_rate"],
)
def test_a_part_of_a_file_declares_no_more_bytes_than_a_file_reader_counts(
    content_type: ContentType,
    sample_rate: int,
    bit_depth: int,
    header: int,
    second: int,
    seconds: int,
) -> None:
    """The size of the file is twelve hours of audio, or fewer whole seconds below 2 GiB."""
    output_format = AudioFormat(
        content_type=content_type, sample_rate=sample_rate, bit_depth=bit_depth, channels=2
    )

    size = declared_stream_size(output_format, MAX_FILE_SIZE_BYTES)

    # whole seconds, so the size ends on a frame of the audio
    assert size == header + seconds * second
    # what a player that counts the bytes of a file in 32 bits with a sign can hold
    assert size < 2**31
    assert size <= declared_stream_size(output_format)


def test_a_part_of_a_flac_file_declares_the_size_its_resolved_bit_rate_gives() -> None:
    """The format of a stream carries a bit rate, which the size of a file in FLAC follows."""
    output_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16, channels=2
    )
    # as the format a player gets a stream in is resolved
    output_format.bit_rate = get_bit_rate(output_format)

    assert output_format.bit_rate == 1054
    # 16299 seconds: the size a Cambridge Audio NP30 was seen to ask the whole file with
    assert declared_stream_size(output_format, MAX_FILE_SIZE_BYTES) == 2_147_393_250


@pytest.mark.parametrize(
    ("content_type", "bit_depth", "channels", "data_size"),
    [
        (ContentType.WAV, 16, 2, 2_146_788_000),
        (ContentType.WAV, 24, 2, 2_146_964_400),
        # more than two channels have a longer header
        (ContentType.WAV, 24, 6, 2_147_229_000),
        (ContentType.FLAC, 16, 2, None),
        (ContentType.MP3, 16, 2, None),
        (ContentType.PCM_S16LE, 16, 2, None),
    ],
    ids=["wav", "wav_24_bit", "wav_5.1", "flac", "mp3", "pcm"],
)
def test_the_header_of_a_wav_stream_declares_the_audio_of_the_file(
    content_type: ContentType, bit_depth: int, channels: int, data_size: int | None
) -> None:
    """The header of a WAV stream and the audio it declares are the size of the file."""
    output_format = AudioFormat(
        content_type=content_type, sample_rate=44100, bit_depth=bit_depth, channels=channels
    )

    assert declared_wav_data_size(output_format) == data_size
    if data_size is not None:
        header = create_streaming_wave_header(output_format, data_size)
        size = declared_stream_size(output_format, MAX_FILE_SIZE_BYTES)
        assert len(header) + data_size == size
        assert int.from_bytes(header[4:8], "little") == size - 8


@pytest.mark.parametrize(
    ("byte_range", "fmt", "part"),
    [
        ("bytes=0-127999", "mp3", range(128_000)),
        # the whole file of a stream in FLAC, as an NP30 was seen to ask for it
        ("bytes=0-2147393249", "flac", range(2_147_393_250)),
        # the longest number a place in a file has
        ("bytes=0-18446744073709551615", "mp3", range(2**64)),
        ("bytes=0-0", "mp3", range(1)),
        # the unit of a range is read in any case
        ("Bytes=0-1", "mp3", range(2)),
        ("BYTES=0-1", "flac", range(2)),
        (" bytes=0-1 ", "mp3", range(2)),
        # behind the RIFF chunk of the header of a WAV stream, and at its last byte
        ("bytes=12-2146788043", "wav", range(12, 2_146_788_044)),
        ("bytes=43-127999", "wav", range(43, 128_000)),
    ],
)
def test_a_range_with_both_ends_from_the_start_of_a_stream_is_a_part(
    byte_range: str, fmt: str, part: range
) -> None:
    """A request that names both ends and starts where every stream is the same asks a part."""
    assert asked_stream_part(_request(byte_range, fmt), _player()) == part


@pytest.mark.parametrize(
    ("method", "byte_range", "fmt", "asks_parts"),
    [
        ("GET", None, "mp3", True),
        # a player that continues a stream it lost, as a Cast receiver does
        ("GET", "bytes=0-", "mp3", True),
        ("GET", "bytes=4096-", "mp3", True),
        # a look at the end of a file
        ("GET", "bytes=-128", "mp3", True),
        ("GET", "bytes=0-99,200-299", "mp3", True),
        ("GET", "bytes=100-99", "wav", True),
        ("GET", "bytes=12-5", "wav", True),
        # a number that names no place in a file, also one too long to read as a number
        ("GET", f"bytes=0-{'9' * 21}", "mp3", True),
        ("GET", f"bytes={'0' * 21}-5", "mp3", True),
        ("GET", f"bytes=0-{'9' * 5000}", "mp3", True),
        ("GET", f"bytes={'0' * 5000}-5", "mp3", True),
        ("GET", "items=0-99", "mp3", True),
        # further on a new stream is not the file the player read before
        ("GET", "bytes=128000-255999", "mp3", True),
        ("GET", "bytes=127871-127999", "wav", True),
        ("GET", "bytes=44-127999", "wav", True),
        # only a WAV stream starts with a header that is written here
        ("GET", "bytes=12-127999", "flac", True),
        ("GET", "bytes=1-127999", "mp3", True),
        ("HEAD", "bytes=0-127999", "mp3", True),
        ("GET", "bytes=0-127999", "mp3", False),
        ("GET", "bytes=12-127999", "wav", False),
    ],
    ids=[
        "no_range",
        "open_from_the_start",
        "open_from_an_offset",
        "suffix",
        "several_parts",
        "ends_before_it_starts",
        "ends_before_it_starts_inside_the_wav_header",
        "an_end_of_21_digits",
        "a_start_of_21_digits",
        "an_end_of_5000_digits",
        "a_start_of_5000_digits",
        "another_unit",
        "further_on",
        "further_on_in_wav",
        "behind_the_wav_header",
        "inside_no_header_in_flac",
        "inside_no_header_in_mp3",
        "probe",
        "another_player",
        "another_player_in_wav",
    ],
)
def test_any_other_request_is_no_part(
    method: str, byte_range: str | None, fmt: str, asks_parts: bool
) -> None:
    """Every other request is answered as for any player."""
    request = _request(byte_range, fmt, method)

    assert asked_stream_part(request, _player(asks_parts=asks_parts)) is None


def test_a_part_is_answered_as_a_part_of_a_file_of_the_declared_size() -> None:
    """The response says which bytes it holds, of how many, with the headers of the stream."""
    part = StreamPart(range(12, 128_000), MP3_FORMAT, HEADERS)

    assert part.response.status == 206
    assert part.response.headers["Content-Range"] == f"bytes 12-127999/{MP3_DECLARED_SIZE}"
    assert part.response.content_length == 127_988
    assert part.response.headers["Accept-Ranges"] == "bytes"
    assert part.response.headers["Content-Type"] == "audio/mpeg"
    assert part.response.headers["icy-name"] == "Station"
    assert not part.sent
    assert not part.read_out


def test_a_part_that_ends_past_the_declared_size_ends_at_it() -> None:
    """A player that asks for more than the file holds gets the file up to its end."""
    part = StreamPart(range(2**32), MP3_FORMAT, HEADERS)

    assert part.response.headers["Content-Range"] == (
        f"bytes 0-{MP3_DECLARED_SIZE - 1}/{MP3_DECLARED_SIZE}"
    )
    assert part.response.content_length == MP3_DECLARED_SIZE


@pytest.mark.parametrize(
    ("asked", "chunk_size"),
    [(range(100_000), 700), (range(12, 100_000), 700), (range(12, 30), 44), (range(1), 700)],
    ids=["from_the_start", "inside_the_header", "inside_one_chunk", "one_byte"],
)
async def test_a_part_is_cut_from_a_stream_which_ends_with_it(
    asked: range, chunk_size: int
) -> None:
    """The bytes asked for are sent and nothing else, and the stream behind them is closed."""
    audio = _Audio(chunk_size=chunk_size)
    part = StreamPart(asked, MP3_FORMAT, HEADERS)

    body = b"".join([piece async for piece in part.cut(audio.read())])

    assert body == AUDIO[asked.start : asked.stop]
    assert audio.closed
    assert part.sent
    # the part ends before the size the file declares
    assert not part.read_out
    assert part.response.keep_alive is not False


async def test_a_part_counts_as_sent_once_its_player_took_the_last_bytes() -> None:
    """A player that hangs up during the last bytes did not get its part."""
    audio = _Audio()
    part = StreamPart(range(1_400), MP3_FORMAT, HEADERS)
    pieces = part.cut(audio.read())

    assert [len(await anext(pieces)) for _ in range(2)] == [700, 700]
    assert not part.sent
    await pieces.aclose()

    assert not part.sent
    assert audio.closed
    assert part.response.keep_alive is False


async def test_a_part_read_up_to_the_declared_size_is_read_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that got the last byte of the file has read all there is of it."""
    monkeypatch.setattr(
        "music_assistant.controllers.streams.declared_length.declared_stream_size",
        lambda _output_format, _max_bytes: 50_000,
    )
    whole = StreamPart(range(60_000), MP3_FORMAT, HEADERS)
    start = StreamPart(range(49_999), MP3_FORMAT, HEADERS)

    whole_body = b"".join([piece async for piece in whole.cut(_Audio().read())])
    start_body = b"".join([piece async for piece in start.cut(_Audio().read())])

    assert whole_body == AUDIO[:50_000]
    assert whole.read_out
    assert start_body == AUDIO[:49_999]
    assert start.sent
    assert not start.read_out


async def test_a_part_that_ends_before_its_last_byte_closes_the_connection() -> None:
    """A stream that ends short of the part leaves a player that waits: the connection closes."""
    audio = _Audio(length=90_000)
    part = StreamPart(range(100_000), MP3_FORMAT, HEADERS)

    body = b"".join([piece async for piece in part.cut(audio.read())])

    assert body == AUDIO[:90_000]
    assert not part.sent
    assert not part.read_out
    assert part.response.keep_alive is False
