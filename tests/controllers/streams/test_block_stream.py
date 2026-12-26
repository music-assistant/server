"""
Tests for a stream without a length that its player reads in blocks.

Such a player asks for one part after the other, each with a Range request that names both
ends, and asks again for bytes it got shortly before. Every part comes from the one encode of
the stream, of which a window of the last bytes is kept in memory.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.block_stream import (
    IDLE_TIMEOUT,
    TAIL_PROBE_BYTES,
    BlockStream,
    asked_block,
    declared_block_stream_size,
    declared_wav_data_size,
    serve_block,
)
from music_assistant.helpers.audio import create_streaming_wave_header
from music_assistant.models.player_protocol import PlaybackQuirk
from tests.controllers.streams.route_rig import Download, always_connected

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

pytestmark = pytest.mark.usefixtures("virtual_clock")

# audio in which every place differs from the places around it
AUDIO = bytes(place % 251 for place in range(200_000))
DECLARED_SIZE = 1_728_000_000
HEADERS = {"Content-Type": "audio/mpeg", "icy-name": "Station"}
PATH = "/source/session/player/renderer.mp3"


class _Encode:
    """The encode of a stream, which writes what a test lets it write."""

    def __init__(self) -> None:
        """Initialize the encode."""
        self.written = 0
        self.starts = 0
        # whether the encode was closed, which releases the source behind it
        self.closed = False
        self._chunks: asyncio.Queue[bytes | None] = asyncio.Queue()

    def write(self, up_to: int, chunk_size: int = 700) -> None:
        """
        Let the encode write the audio up to a place, in chunks.

        :param up_to: The place in the audio the encode writes up to.
        :param chunk_size: The size of a chunk.
        """
        for start in range(self.written, up_to, chunk_size):
            self._chunks.put_nowait(AUDIO[start : min(start + chunk_size, up_to)])
        self.written = up_to

    def end(self) -> None:
        """Let the encode end, as when its source ended."""
        self._chunks.put_nowait(None)

    async def run(self) -> AsyncGenerator[bytes]:
        """Yield what the test lets the encode write."""
        self.starts += 1
        try:
            while (chunk := await self._chunks.get()) is not None:
                yield chunk
        finally:
            self.closed = True


def _stream(
    encode: _Encode,
    *,
    window_bytes: int = 100_000,
    still_wanted: Callable[[], bool] = always_connected,
    declared_size: int = DECLARED_SIZE,
    on_read_out: Callable[[], object] | None = None,
) -> BlockStream:
    """
    Return a running stream that keeps what an encode writes.

    :param encode: The encode of the stream.
    :param window_bytes: The bytes the stream keeps.
    :param still_wanted: Reports whether the stream is still wanted.
    :param declared_size: The size the stream declares, in bytes.
    :param on_read_out: Called when the player read the stream up to that size, if a test
        looks at that.
    """
    blocks = BlockStream(
        declared_size, HEADERS, still_wanted, on_read_out or MagicMock(), MagicMock(), window_bytes
    )
    blocks.start(encode.run())
    return blocks


async def _read(blocks: BlockStream, start: int, stop: int) -> bytes:
    """
    Return the bytes a request reads of a part of a stream.

    :param blocks: The stream.
    :param start: Offset of the first byte of the part.
    :param stop: Offset after the last byte of the part.
    """
    return b"".join([chunk async for chunk in blocks.read(range(start, stop), always_connected)])


async def _fetch(
    blocks: BlockStream | None, byte_range: str, logger: MagicMock | None = None
) -> tuple[web.StreamResponse, bytes]:
    """
    Let a player fetch a part of a stream, and return the response and its body.

    :param blocks: The stream, None when there is none for the request.
    :param byte_range: The bytes the player asks for, as `first-last`.
    :param logger: The logger of the answer.
    """
    download = Download()
    request = make_mocked_request(
        "GET",
        PATH,
        headers={"Range": f"bytes={byte_range}"},
        writer=download.writer,
        protocol=download.protocol,
        transport=download.transport,
    )
    first, last = (int(end) for end in byte_range.split("-"))
    resp = await serve_block(request, blocks, range(first, last + 1), logger or MagicMock())
    return resp, bytes(download.body)


async def _ended(blocks: BlockStream) -> None:
    """
    Wait until a stream has ended and its encode is closed.

    :param blocks: The stream.
    """
    assert blocks._task is not None
    await asyncio.gather(blocks._task, return_exceptions=True)


def _player(*, reads_in_blocks: bool) -> MagicMock:
    """
    Return the protocol of a player.

    :param reads_in_blocks: Whether a player of the protocol may read a stream in blocks.
    """
    return MagicMock(
        playback_quirks={PlaybackQuirk.READS_STREAMS_IN_BLOCKS} if reads_in_blocks else set()
    )


@pytest.mark.parametrize(
    ("byte_range", "part"),
    [
        ("bytes=0-127999", range(128000)),
        ("bytes=127871-127999", range(127871, 128000)),
        ("bytes=128000-255999", range(128000, 256000)),
        ("bytes=5-5", range(5, 6)),
    ],
)
def test_a_range_with_both_ends_is_a_block(byte_range: str, part: range) -> None:
    """A request that names the first and the last byte it wants asks for that part."""
    request = make_mocked_request("GET", PATH, headers={"Range": byte_range})

    assert asked_block(request, _player(reads_in_blocks=True)) == part


@pytest.mark.parametrize(
    ("method", "byte_range", "reads_in_blocks"),
    [
        ("GET", None, True),
        # a player that continues a stream it lost, as a Cast receiver does
        ("GET", "bytes=0-", True),
        ("GET", "bytes=4096-", True),
        # a probe of the end of a stream
        ("GET", "bytes=-128", True),
        ("GET", "bytes=0-99,200-299", True),
        ("GET", "bytes=100-99", True),
        ("GET", "items=0-99", True),
        ("HEAD", "bytes=0-127999", True),
        # a player of a protocol that reads a stream as a stream
        ("GET", "bytes=0-127999", False),
    ],
    ids=[
        "no_range",
        "open_from_the_start",
        "open_from_an_offset",
        "suffix",
        "several_parts",
        "ends_before_it_starts",
        "another_unit",
        "probe",
        "another_protocol",
    ],
)
def test_any_other_request_is_no_block(
    method: str, byte_range: str | None, reads_in_blocks: bool
) -> None:
    """Only a GET for one part with both ends, of a protocol that reads in blocks, is a block."""
    request = make_mocked_request(
        method, PATH, headers={"Range": byte_range} if byte_range else None
    )

    assert asked_block(request, _player(reads_in_blocks=reads_in_blocks)) is None


@pytest.mark.parametrize(
    ("content_type", "sample_rate", "bit_depth", "header", "second", "seconds"),
    [
        (ContentType.MP3, 44100, 16, 0, 40_000, 12 * 3600),
        (ContentType.WAV, 44100, 16, 44, 176_400, 12_170),
        (ContentType.WAV, 96000, 24, 44, 576_000, 3_727),
    ],
    ids=["mp3", "wav", "wav_at_a_high_rate"],
)
def test_a_stream_declares_no_more_bytes_than_a_file_reader_counts(
    content_type: ContentType,
    sample_rate: int,
    bit_depth: int,
    header: int,
    second: int,
    seconds: int,
) -> None:
    """The declared size is twelve hours of audio, or fewer whole seconds below 2 GiB."""
    output_format = AudioFormat(
        content_type=content_type, sample_rate=sample_rate, bit_depth=bit_depth, channels=2
    )

    size = declared_block_stream_size(output_format)

    # whole seconds, so the size ends on a frame of the audio
    assert size == header + seconds * second
    # what a player that counts the bytes of a file in 32 bits with a sign can hold
    assert size < 2**31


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
def test_the_header_of_a_wav_stream_declares_the_audio_of_the_declared_size(
    content_type: ContentType, bit_depth: int, channels: int, data_size: int | None
) -> None:
    """The header of a WAV stream and the audio it declares are the size the stream declares."""
    output_format = AudioFormat(
        content_type=content_type, sample_rate=44100, bit_depth=bit_depth, channels=channels
    )

    assert declared_wav_data_size(output_format) == data_size
    if data_size is not None:
        header = create_streaming_wave_header(output_format, data_size)
        assert len(header) + data_size == declared_block_stream_size(output_format)
        assert int.from_bytes(header[4:8], "little") == len(header) + data_size - 8


async def test_blocks_asked_in_order_join_to_the_output_of_the_encode() -> None:
    """Every block is its part of the one encode, which starts once."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(30_000)

    parts = [await _read(blocks, start, start + 10_000) for start in (0, 10_000, 20_000)]

    assert b"".join(parts) == AUDIO[:30_000]
    assert encode.starts == 1
    blocks.close()


async def test_a_block_from_the_recent_past_is_read_again() -> None:
    """A player that asks again for bytes it got shortly before gets the same bytes."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(30_000)
    assert await _read(blocks, 0, 30_000) == AUDIO[:30_000]

    assert await _read(blocks, 9_871, 10_000) == AUDIO[9_871:10_000]
    assert await _read(blocks, 0, 10_000) == AUDIO[:10_000]
    assert encode.starts == 1
    blocks.close()


async def test_a_block_ahead_of_the_encode_waits_for_it() -> None:
    """A request for bytes the encode has not written yet is answered once it wrote them."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(12_000)
    block = asyncio.create_task(_read(blocks, 10_000, 20_000))

    await asyncio.sleep(5)
    assert not block.done()
    encode.write(25_000)

    assert await block == AUDIO[10_000:20_000]
    blocks.close()


async def test_bytes_that_left_the_window_are_no_longer_served() -> None:
    """A part that starts before the bytes the stream keeps is refused, as is one far ahead."""
    encode = _Encode()
    blocks = _stream(encode, window_bytes=10_000)
    encode.write(50_000)
    await asyncio.sleep(1)

    assert blocks.window.stop == 50_000
    assert not blocks.serves(0)
    assert not blocks.serves(blocks.window.start - 1)
    assert await _read(blocks, 0, 10_000) == b""
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch(blocks, "0-9999")
    assert refusal.value.headers["Content-Range"] == f"bytes */{DECLARED_SIZE}"
    # what the stream still keeps, and what its encode gets to soon, is served
    assert blocks.serves(blocks.window.start)
    assert blocks.serves(50_000 + 10_000)
    assert not blocks.serves(50_000 + 10_001)
    blocks.close()


async def test_the_bytes_kept_stay_within_the_window() -> None:
    """However much the encode writes, the stream keeps its last bytes and no more."""
    encode = _Encode()
    # a window that starts inside a chunk at every look below
    blocks = _stream(encode, window_bytes=10_300)

    for written in range(5_000, 200_001, 5_000):
        encode.write(written, chunk_size=700)
        await asyncio.sleep(0.1)
        kept = sum(len(chunk) for _end, chunk in blocks._chunks)
        assert kept == len(blocks.window)
        assert min(written, 10_300) <= kept < 10_300 + 700
        assert await _read(blocks, written - kept, written) == AUDIO[written - kept : written]
    blocks.close()


async def test_a_stream_nobody_reads_ends_after_the_idle_time_and_releases_its_source() -> None:
    """A player that asks for nothing more let the stream go: its encode is closed."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(20_000)
    assert await _read(blocks, 0, 10_000) == AUDIO[:10_000]

    await asyncio.sleep(IDLE_TIMEOUT - 1)
    assert blocks.wanted()
    assert blocks.in_use
    await asyncio.sleep(2)
    await _ended(blocks)

    assert not blocks.wanted()
    assert encode.closed
    assert not blocks._chunks
    assert not blocks.serves(10_000)
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch(blocks, "10000-19999")
    # the stream ends where the player is
    assert refusal.value.headers["Content-Range"] == "bytes */10000"


async def test_a_stream_that_is_read_runs_on_past_the_idle_time() -> None:
    """Every block a player reads keeps the stream, also one that waits for the encode."""
    encode = _Encode()
    blocks = _stream(encode)

    for start in range(0, 50_000, 10_000):
        encode.write(start + 10_000)
        assert await _read(blocks, start, start + 10_000) == AUDIO[start : start + 10_000]
        await asyncio.sleep(IDLE_TIMEOUT - 5)
    waiting = asyncio.create_task(_read(blocks, 50_000, 60_000))
    await asyncio.sleep(IDLE_TIMEOUT * 2)

    assert blocks.wanted()
    assert not encode.closed
    encode.write(60_000)
    assert await waiting == AUDIO[50_000:60_000]
    blocks.close()


async def test_a_stream_that_is_no_longer_wanted_ends_and_releases_its_source() -> None:
    """A playback session that ended takes its stream with it, and a request that waits."""
    encode = _Encode()
    wanted = True
    blocks = _stream(encode, still_wanted=lambda: wanted)
    encode.write(5_000)
    waiting = asyncio.create_task(_read(blocks, 0, 10_000))
    await asyncio.sleep(1)

    wanted = False
    await _ended(blocks)

    assert await waiting == AUDIO[:5_000]
    assert not blocks.wanted()
    assert encode.closed


async def test_closing_a_stream_ends_its_encode_and_a_request_that_waits() -> None:
    """A released stream gives up its bytes and closes the encode behind it."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(5_000)
    waiting = asyncio.create_task(_read(blocks, 0, 10_000))
    await asyncio.sleep(1)

    blocks.close()
    await _ended(blocks)

    assert await waiting == AUDIO[:5_000]
    assert encode.closed
    assert not blocks._chunks
    assert not blocks.in_use


async def test_a_stream_closed_as_it_starts_still_ends_its_encode() -> None:
    """An encode gives back what it holds when it ends, which one that never ran would not."""
    encode = _Encode()
    blocks = _stream(encode)

    blocks.close()
    await _ended(blocks)

    assert encode.starts == 1
    assert encode.closed


async def test_an_encode_that_ended_gives_the_stream_its_real_size() -> None:
    """Once the source ended, the stream is as long as what its encode wrote."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(25_000)
    encode.end()
    await asyncio.sleep(1)

    assert blocks.ended
    assert blocks.size == 25_000
    resp, body = await _fetch(blocks, "20000-29999")
    assert resp.headers["Content-Range"] == "bytes 20000-24999/25000"
    assert body == AUDIO[20_000:25_000]
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch(blocks, "25000-29999")
    assert refusal.value.headers["Content-Range"] == "bytes */25000"
    blocks.close()


async def test_a_block_is_answered_as_a_part_of_a_stream_with_the_declared_size() -> None:
    """The answer names the bytes it holds and the size the stream declares, and is logged."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(30_000)
    logger = MagicMock()

    resp, body = await _fetch(blocks, "10000-19999", logger)

    assert resp.status == 206
    assert resp.headers["Content-Range"] == f"bytes 10000-19999/{DECLARED_SIZE}"
    assert resp.content_length == 10_000
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.headers["Content-Type"] == "audio/mpeg"
    assert resp.headers["icy-name"] == "Station"
    assert body == AUDIO[10_000:20_000]
    assert resp.keep_alive
    logger.debug.assert_called_once()
    assert logger.debug.call_args.args[1:] == ("10000-19999", PATH, 10_000, 10_000, "", 0, 30_000)
    blocks.close()


async def test_a_look_at_the_end_of_the_declared_size_gets_zeros() -> None:
    """A renderer that looks for a tag at the end of a stream that never ends finds none."""
    encode = _Encode()
    on_read_out = MagicMock()
    blocks = _stream(encode, on_read_out=on_read_out)
    encode.write(30_000)

    resp, body = await _fetch(blocks, f"{DECLARED_SIZE - 128}-{DECLARED_SIZE - 1}")

    assert resp.status == 206
    assert resp.headers["Content-Range"] == (
        f"bytes {DECLARED_SIZE - 128}-{DECLARED_SIZE - 1}/{DECLARED_SIZE}"
    )
    assert body == bytes(128)
    # more than a look at the end is a part the encode never gets to
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable):
        await _fetch(blocks, f"{DECLARED_SIZE - TAIL_PROBE_BYTES - 1}-{DECLARED_SIZE - 1}")
    on_read_out.assert_not_called()
    blocks.close()


async def test_the_last_block_of_the_declared_size_gets_its_audio_and_is_reported_once() -> None:
    """A player that read up to the size the stream declares holds all of it, and asks no more."""
    encode = _Encode()
    on_read_out = MagicMock()
    blocks = _stream(encode, declared_size=30_000, on_read_out=on_read_out)
    encode.write(40_000)

    for byte_range in ("0-9999", "10000-19999"):
        await _fetch(blocks, byte_range)
    on_read_out.assert_not_called()
    resp, body = await _fetch(blocks, "20000-29999")

    assert resp.headers["Content-Range"] == "bytes 20000-29999/30000"
    assert body == AUDIO[20_000:30_000]
    on_read_out.assert_called_once_with()
    # a player asks for bytes it got shortly before, and a part ends at the declared size
    for byte_range in ("20000-29999", "29872-29999", "25000-39999"):
        assert (await _fetch(blocks, byte_range))[0].status == 206
    on_read_out.assert_called_once_with()
    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch(blocks, "30000-39999")
    assert refusal.value.headers["Content-Range"] == "bytes */30000"
    blocks.close()


async def test_a_look_at_the_end_is_one_only_ahead_of_the_encode() -> None:
    """The last bytes are zeros until the encode gets to them, and the audio from then on."""
    encode = _Encode()
    on_read_out = MagicMock()
    blocks = _stream(encode, declared_size=30_000, on_read_out=on_read_out)
    encode.write(29_871)
    await asyncio.sleep(1)

    assert (await _fetch(blocks, "29872-29999"))[1] == bytes(128)
    on_read_out.assert_not_called()

    # the encode is at the first byte of the part: its player read the stream up to there
    encode.write(29_872)
    fetch = asyncio.create_task(_fetch(blocks, "29872-29999"))
    await asyncio.sleep(1)
    assert not fetch.done()
    encode.write(40_000)

    assert (await fetch)[1] == AUDIO[29_872:30_000]
    on_read_out.assert_called_once_with()
    blocks.close()


async def test_a_last_block_that_ends_short_is_not_reported() -> None:
    """A player that did not get the last bytes of the declared size did not read it out."""
    encode = _Encode()
    on_read_out = MagicMock()
    blocks = _stream(encode, declared_size=30_000, on_read_out=on_read_out)
    encode.write(25_000)
    fetch = asyncio.create_task(_fetch(blocks, "20000-29999"))
    await asyncio.sleep(1)

    blocks.close()

    assert (await fetch)[1] == AUDIO[20_000:25_000]
    on_read_out.assert_not_called()


async def test_a_block_of_a_stream_that_does_not_run_is_refused() -> None:
    """Without a stream a part past the first byte ends where the player asks."""
    logger = MagicMock()

    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as refusal:
        await _fetch(None, "128000-255999", logger)

    assert refusal.value.headers["Content-Range"] == "bytes */128000"
    logger.debug.assert_called_once()


async def test_a_block_cut_short_closes_its_connection() -> None:
    """A part that ends before its announced length does not leave its player waiting."""
    encode = _Encode()
    blocks = _stream(encode)
    encode.write(15_000)
    fetch = asyncio.create_task(_fetch(blocks, "10000-19999"))
    await asyncio.sleep(1)

    blocks.close()
    resp, body = await fetch

    assert body == AUDIO[10_000:15_000]
    assert resp.content_length == 10_000
    assert not resp.keep_alive
