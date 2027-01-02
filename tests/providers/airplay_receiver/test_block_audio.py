"""Tests for the reader of shairport-sync's blockaudio pipe."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import zlib
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from music_assistant.helpers.live_timing import LiveTiming
from music_assistant.helpers.timeline_clock import raw_clock_ns
from music_assistant.providers.airplay_receiver.block_audio import (
    CRC_OFFSET,
    FLAG_FLUSH,
    FLAG_STOP,
    FLAG_TIMED,
    HEADER,
    MAGIC,
    MAX_QUEUED_SECONDS,
    BlockAudioParser,
    BlockAudioReader,
    PcmFormat,
    PipeRecord,
)

if TYPE_CHECKING:
    from pathlib import Path

RATE = 44100
CHANNELS = 2
BYTES_PER_FRAME = 4
CD = PcmFormat(RATE, CHANNELS, 16)
HI_RES = PcmFormat(48000, CHANNELS, 24)
SECOND_NS = 1_000_000_000


class _Writer:
    """Writes records the way shairport-sync's blockaudio backend does."""

    def __init__(self) -> None:
        self.sequence = 0

    def record(
        self,
        flags: int,
        frames: int = 0,
        play_ns: int = 0,
        fill: int = 1,
        fmt: PcmFormat | int = CD,
        extra_header: bytes = b"",
    ) -> bytes:
        frame_size = fmt.bytes_per_frame if isinstance(fmt, PcmFormat) else BYTES_PER_FRAME
        payload = bytes([fill]) * frames * frame_size
        header_length = HEADER.size + len(extra_header)
        header = bytearray(
            HEADER.pack(
                MAGIC,
                1,
                header_length,
                len(payload),
                self.sequence,
                0,
                flags,
                0,
                fmt.encode() if isinstance(fmt, PcmFormat) else fmt,
                1234 if flags & FLAG_TIMED else 0,
                play_ns,
            )
            + extra_header
        )
        header[CRC_OFFSET : CRC_OFFSET + 4] = zlib.crc32(header).to_bytes(4, sys.byteorder)
        self.sequence = (self.sequence + 1) & 0xFFFFFFFF
        return bytes(header) + payload


def _stream() -> bytes:
    writer = _Writer()
    return (
        writer.record(0, 10, fill=0)
        + writer.record(FLAG_TIMED, 352, SECOND_NS)
        + writer.record(FLAG_FLUSH)
        + writer.record(FLAG_TIMED, 352, 2 * SECOND_NS, fill=2)
        + writer.record(FLAG_FLUSH | FLAG_STOP)
    )


EXPECTED = [
    PipeRecord(0, 0, bytes(40), CD),
    PipeRecord(FLAG_TIMED, SECOND_NS, b"\x01" * 1408, CD),
    PipeRecord(FLAG_FLUSH, 0, b""),
    PipeRecord(FLAG_TIMED, 2 * SECOND_NS, b"\x02" * 1408, CD),
    PipeRecord(FLAG_FLUSH | FLAG_STOP, 0, b""),
]


@pytest.mark.parametrize(
    ("pcm_format", "encoded"),
    [
        pytest.param(CD, (2 << 25) | (22050 << 6) | 3, id="S16_LE"),
        pytest.param(HI_RES, (2 << 25) | (24000 << 6) | 7, id="S24_3LE"),
    ],
)
def test_format_matches_shairport_sync(pcm_format: PcmFormat, encoded: int) -> None:
    """A format is encoded and decoded the way shairport-sync does."""
    assert pcm_format.encode() == encoded
    assert PcmFormat.decode(encoded) == pcm_format


@pytest.mark.parametrize("encoded", [0, (2 << 25) | (22050 << 6) | 4, 3, (22050 << 6) | 3])
def test_format_that_is_no_little_endian_pcm(encoded: int) -> None:
    """No format, big-endian samples, or no rate or channels at all, is no usable format."""
    assert PcmFormat.decode(encoded) is None


@pytest.mark.parametrize("split", range(0, len(_stream()), 7))
def test_records_split_across_reads(split: int) -> None:
    """Records come out whole wherever the reads split them."""
    stream = _stream()
    parser = BlockAudioParser()
    records = parser.feed(stream[:split]) + parser.feed(stream[split:])
    assert records == EXPECTED
    assert parser.discontinuities == 0


def test_reading_from_the_middle_of_a_record() -> None:
    """A reader that starts mid-stream finds the next record and has lost nothing yet."""
    stream = _stream()
    parser = BlockAudioParser()
    second = len(EXPECTED[0].pcm) + HEADER.size
    assert parser.feed(stream[second - 7 :]) == EXPECTED[1:]
    assert parser.discontinuities == 0


def test_resync_after_garbage() -> None:
    """Bytes that are no record are skipped, and the next record says records were lost."""
    writer = _Writer()
    parser = BlockAudioParser()
    parser.feed(writer.record(FLAG_TIMED, 10, SECOND_NS))
    records = parser.feed(
        b"\x00" * 100 + MAGIC + b"\x00" * 50 + writer.record(FLAG_TIMED, 352, SECOND_NS)
    )
    assert records == [PipeRecord(FLAG_TIMED, SECOND_NS, b"\x01" * 1408, CD, discontinuity=True)]
    assert parser.discontinuities == 1


def test_header_with_a_wrong_crc_is_skipped() -> None:
    """A header whose CRC doesn't match is garbage, however plausible it looks."""
    writer = _Writer()
    parser = BlockAudioParser()
    parser.feed(writer.record(FLAG_TIMED, 10, SECOND_NS))
    broken = bytearray(writer.record(FLAG_TIMED, 352, 5 * SECOND_NS))
    broken[32] ^= 0xFF  # the play time
    records = parser.feed(bytes(broken) + writer.record(FLAG_FLUSH))
    assert records == [PipeRecord(FLAG_FLUSH, 0, b"", discontinuity=True)]


def test_gap_in_the_sequence_is_a_discontinuity() -> None:
    """A record that doesn't follow the one before says records were lost."""
    writer = _Writer()
    parser = BlockAudioParser()
    parser.feed(writer.record(FLAG_TIMED, 10, SECOND_NS))
    writer.sequence += 3
    assert parser.feed(writer.record(FLAG_TIMED, 10, 2 * SECOND_NS)) == [
        PipeRecord(FLAG_TIMED, 2 * SECOND_NS, b"\x01" * 40, CD, discontinuity=True)
    ]
    assert parser.discontinuities == 1


def test_sequence_wraps_around() -> None:
    """The sequence number wraps around without counting as a gap."""
    writer = _Writer()
    writer.sequence = 0xFFFFFFFF
    parser = BlockAudioParser()
    parser.feed(writer.record(FLAG_TIMED, 10, SECOND_NS) + writer.record(FLAG_FLUSH))
    assert writer.sequence == 1
    assert parser.discontinuities == 0


def test_longer_header_of_a_later_version_is_read() -> None:
    """Fields a later version appends to the header are skipped."""
    writer = _Writer()
    parser = BlockAudioParser()
    records = parser.feed(writer.record(FLAG_TIMED, 352, SECOND_NS, extra_header=b"\xab" * 8))
    assert records == [EXPECTED[1]]


def test_format_can_change_between_records() -> None:
    """Every record is read in the format it carries."""
    writer = _Writer()
    records = BlockAudioParser().feed(
        writer.record(FLAG_TIMED, 352, SECOND_NS)
        + writer.record(FLAG_TIMED, 352, 2 * SECOND_NS, fmt=HI_RES)
    )
    assert records == [
        PipeRecord(FLAG_TIMED, SECOND_NS, b"\x01" * 352 * 4, CD),
        PipeRecord(FLAG_TIMED, 2 * SECOND_NS, b"\x01" * 352 * 6, HI_RES),
    ]


def test_audio_in_an_unsupported_format_is_skipped() -> None:
    """A record that isn't little-endian PCM is dropped, as lost audio."""
    writer = _Writer()
    parser = BlockAudioParser()
    other = (CHANNELS << 25) | (RATE // 2 << 6) | 4  # S16_BE
    records = parser.feed(
        writer.record(FLAG_TIMED, 352, SECOND_NS)
        + writer.record(FLAG_TIMED, 352, 2 * SECOND_NS, fmt=other)
        + writer.record(FLAG_TIMED, 352, 3 * SECOND_NS)
    )
    assert [record.play_ns for record in records] == [SECOND_NS, 3 * SECOND_NS]
    assert records[1].discontinuity
    assert parser.rejected_formats == {other}


@pytest.mark.parametrize("kept", [0, 10, 1400, 1405])
def test_record_cut_short_is_dropped(kept: int) -> None:
    """A record cut short ends where the next record starts, even inside its payload."""
    writer = _Writer()
    parser = BlockAudioParser()
    parser.feed(writer.record(FLAG_TIMED, 10, SECOND_NS))
    cut = writer.record(FLAG_TIMED, 352, 2 * SECOND_NS)[: HEADER.size + kept]
    records = parser.feed(cut + writer.record(FLAG_TIMED, 352, 3 * SECOND_NS, fill=3))
    assert records == [
        PipeRecord(FLAG_TIMED, 3 * SECOND_NS, b"\x03" * 1408, CD, discontinuity=True)
    ]


def test_record_cut_short_does_not_hold_back_the_next() -> None:
    """The next record comes out right away, not once the cut record's length has arrived."""
    writer = _Writer()
    parser = BlockAudioParser()
    parser.feed(writer.record(FLAG_TIMED, 10, SECOND_NS))
    cut = writer.record(FLAG_TIMED, 5 * RATE, 2 * SECOND_NS)[: HEADER.size + 1000]
    assert parser.feed(cut) == []
    assert parser.feed(writer.record(FLAG_FLUSH)) == [
        PipeRecord(FLAG_FLUSH, 0, b"", discontinuity=True)
    ]


def test_audio_that_looks_like_a_header_is_audio() -> None:
    """The magic in the audio, without a header around it, doesn't cut the record."""
    writer = _Writer()
    parser = BlockAudioParser()
    record = bytearray(writer.record(FLAG_TIMED, 352, SECOND_NS))
    record[HEADER.size + 100 : HEADER.size + 100 + HEADER.size] = MAGIC + bytes(HEADER.size - 4)
    records = parser.feed(bytes(record))
    assert [r.pcm for r in records] == [bytes(record[HEADER.size :])]
    assert not records[0].discontinuity


def test_audio_ending_like_the_magic_is_not_held_back() -> None:
    """A record whose audio ends in the start of the magic comes out right away."""
    writer = _Writer()
    parser = BlockAudioParser()
    record = bytearray(writer.record(FLAG_TIMED, 352, SECOND_NS))
    record[-3:] = MAGIC[:3]
    assert parser.feed(bytes(record)) == [
        PipeRecord(FLAG_TIMED, SECOND_NS, bytes(record[HEADER.size :]), CD)
    ]


async def _collect(gen: object, count: int) -> list[bytes]:
    return [await anext(gen) for _ in range(count)]  # type: ignore[call-overload]


def _reader(
    tmp_path: Path, on_format_change: MagicMock | None = None
) -> tuple[BlockAudioReader, str]:
    path = str(tmp_path / "audio")
    os.mkfifo(path)
    logger = logging.getLogger(__name__)
    return BlockAudioReader(path, logger, on_format_change or MagicMock()), path


async def test_reader_times_the_stream(tmp_path: Path) -> None:
    """The reader drops the lead-in, times gaps by continuation and flushes on FLUSH."""
    reader, path = _reader(tmp_path)
    await reader.start()
    timing = LiveTiming(RATE)
    stream = reader.iter_audio(timing, CD)
    first = asyncio.ensure_future(_collect(stream, 2))
    await asyncio.sleep(0)
    writer = _Writer()
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(
            fd,
            writer.record(0, 100, fill=0)  # lead-in
            + writer.record(FLAG_TIMED, 441, SECOND_NS)
            + writer.record(0, 441, fill=0),  # missing packets after timed audio
        )
        assert await asyncio.wait_for(first, 2) == [b"\x01" * 1764, bytes(1764)]
        # the missing packets continue the timed audio
        assert timing.play_time(441, 441, RATE) == (0, SECOND_NS + 10_000_000)

        os.write(
            fd, writer.record(FLAG_FLUSH) + writer.record(FLAG_TIMED, 441, 5 * SECOND_NS, fill=3)
        )
        assert await asyncio.wait_for(anext(stream), 2) == b"\x03" * 1764
        assert timing.epoch == 1
        assert timing.play_time(0, 1323, RATE) == (882, 5 * SECOND_NS)
    finally:
        os.close(fd)
        await reader.stop()
        await stream.aclose()


async def test_lost_records_restart_the_timeline(tmp_path: Path) -> None:
    """After lost records, what was queued is dropped and the next audio starts anew."""
    reader, path = _reader(tmp_path)
    await reader.start()
    timing = LiveTiming(RATE)
    stream = reader.iter_audio(timing, CD)
    writer = _Writer()
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, writer.record(FLAG_TIMED, 441, SECOND_NS))
        assert await asyncio.wait_for(anext(stream), 2) == b"\x01" * 1764
        # a record cut short (e.g. shairport-sync's player cancelled mid-record), and the
        # stop marker that went with it
        cut = writer.record(FLAG_TIMED, 441, SECOND_NS + 10_000_000)[:100]
        writer.record(FLAG_STOP)
        os.write(fd, cut + writer.record(FLAG_TIMED, 441, 7 * SECOND_NS, fill=4))
        assert await asyncio.wait_for(anext(stream), 2) == b"\x04" * 1764
        assert timing.epoch == 1
        assert timing.play_time(441, 441, RATE) == (0, 7 * SECOND_NS)
    finally:
        os.close(fd)
        await reader.stop()
        await stream.aclose()


async def test_new_stream_replaces_the_previous_one(tmp_path: Path) -> None:
    """A second stream takes over and the first one ends."""
    reader, _ = _reader(tmp_path)
    await reader.start()
    first = reader.iter_audio(LiveTiming(RATE), CD)
    pending = asyncio.ensure_future(anext(first))
    await asyncio.sleep(0)
    second = reader.iter_audio(LiveTiming(RATE), CD)
    second_pending = asyncio.ensure_future(anext(second))
    await asyncio.sleep(0)
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(pending, 2)
    second_pending.cancel()
    await reader.stop()


async def test_reader_keeps_up_with_a_long_stream(tmp_path: Path) -> None:
    """A stream that keeps reading never loses audio, however long it runs."""
    reader, path = _reader(tmp_path)
    await reader.start()
    stream = reader.iter_audio(LiveTiming(RATE), CD)
    writer = _Writer()
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    frames = RATE // 100
    try:
        for index in range((MAX_QUEUED_SECONDS + 2) * 100):
            record = writer.record(
                FLAG_TIMED, frames, SECOND_NS + index * 10_000_000, fill=index % 256
            )
            assert os.write(fd, record) == len(record)
            chunk = await asyncio.wait_for(anext(stream), 2)
            assert chunk == bytes([index % 256]) * frames * BYTES_PER_FRAME
    finally:
        os.close(fd)
        await reader.stop()
        await stream.aclose()


async def test_audio_waits_for_the_longest_lead(tmp_path: Path) -> None:
    """With a longest lead, audio is held until that long before it is due."""
    reader, path = _reader(tmp_path)
    await reader.start()
    stream = reader.iter_audio(LiveTiming(RATE), CD, max_lead_ms=1000)
    writer = _Writer()
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        play_ns = raw_clock_ns() + SECOND_NS * 13 // 10
        # what is due earlier doesn't wait
        os.write(fd, writer.record(FLAG_TIMED, 441, play_ns - SECOND_NS, fill=1))
        assert await asyncio.wait_for(anext(stream), 0.2) == b"\x01" * 1764
        os.write(fd, writer.record(FLAG_TIMED, 441, play_ns, fill=2))
        assert await asyncio.wait_for(anext(stream), 2) == b"\x02" * 1764
        assert play_ns - raw_clock_ns() == pytest.approx(SECOND_NS, abs=SECOND_NS // 10)
    finally:
        os.close(fd)
        await reader.stop()
        await stream.aclose()


async def test_flushed_audio_holds_up_nothing(tmp_path: Path) -> None:
    """Audio that a flush drops while it is held doesn't delay what comes after it."""
    reader, path = _reader(tmp_path)
    await reader.start()
    stream = reader.iter_audio(LiveTiming(RATE), CD, max_lead_ms=1000)
    pending = asyncio.ensure_future(anext(stream))
    writer = _Writer()
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        now = raw_clock_ns()
        os.write(fd, writer.record(FLAG_TIMED, 441, now + 60 * SECOND_NS, fill=1))
        await asyncio.sleep(0.05)
        assert not pending.done()
        os.write(fd, writer.record(FLAG_FLUSH))
        await asyncio.sleep(0.05)
        assert not pending.done()
        os.write(fd, writer.record(FLAG_TIMED, 441, now + SECOND_NS, fill=2))
        assert await asyncio.wait_for(pending, 1) == b"\x02" * 1764
    finally:
        os.close(fd)
        await reader.stop()
        await stream.aclose()


async def test_stream_that_holds_audio_ends_with_the_reader(tmp_path: Path) -> None:
    """A stop of the reader ends a stream that waits to hand its audio over."""
    reader, path = _reader(tmp_path)
    await reader.start()
    stream = reader.iter_audio(LiveTiming(RATE), CD, max_lead_ms=1000)
    pending = asyncio.ensure_future(anext(stream))
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, _Writer().record(FLAG_TIMED, 441, raw_clock_ns() + 60 * SECOND_NS))
        await asyncio.sleep(0.05)
        assert not pending.done()
        await reader.stop()
        await asyncio.wait_for(pending, 1)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), 1)
    finally:
        os.close(fd)


async def test_stream_gets_only_audio_in_its_own_format(tmp_path: Path) -> None:
    """A stream ends its audio at a format change, which is reported once for each stream."""
    on_format_change = MagicMock()
    reader, path = _reader(tmp_path, on_format_change)
    await reader.start()
    timing = LiveTiming(HI_RES.sample_rate)
    stream = reader.iter_audio(LiveTiming(RATE), CD)
    first = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0)
    writer = _Writer()
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, writer.record(FLAG_TIMED, 441, SECOND_NS))
        assert await asyncio.wait_for(first, 2) == b"\x01" * 441 * 4
        on_format_change.assert_not_called()

        pending = asyncio.ensure_future(anext(stream))
        for index in range(2):
            play_ns = 2 * SECOND_NS + index * 10_000_000
            os.write(fd, writer.record(FLAG_TIMED, 480, play_ns, fill=2, fmt=HI_RES))
        await asyncio.sleep(0.05)
        assert not pending.done()
        on_format_change.assert_called_once_with(HI_RES)

        # the stream that takes over plays on in the new format
        assert await reader.wait_for_format() == HI_RES
        successor = reader.iter_audio(timing, HI_RES)
        second = asyncio.ensure_future(anext(successor))
        await asyncio.sleep(0)
        os.write(fd, writer.record(FLAG_TIMED, 480, 3 * SECOND_NS, fill=3, fmt=HI_RES))
        assert await asyncio.wait_for(second, 2) == b"\x03" * 480 * 6
        assert timing.play_time(0, 480, HI_RES.sample_rate) == (0, 3 * SECOND_NS)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 2)
        on_format_change.assert_called_once_with(HI_RES)
        await successor.aclose()
    finally:
        os.close(fd)
        await reader.stop()


async def test_format_is_known_from_a_sessions_first_audio(tmp_path: Path) -> None:
    """The lead-in already tells the format, a pause keeps it and the session's end forgets it."""
    reader, path = _reader(tmp_path)
    await reader.start()
    writer = _Writer()
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        waiting = asyncio.ensure_future(reader.wait_for_format())
        os.write(fd, writer.record(FLAG_FLUSH))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        os.write(fd, writer.record(0, 100, fill=0, fmt=HI_RES))
        assert await asyncio.wait_for(waiting, 2) == HI_RES

        os.write(fd, writer.record(FLAG_FLUSH))
        await asyncio.sleep(0.05)
        assert await asyncio.wait_for(reader.wait_for_format(), 2) == HI_RES

        os.write(fd, writer.record(FLAG_FLUSH | FLAG_STOP))
        await asyncio.sleep(0.05)
        waiting = asyncio.ensure_future(reader.wait_for_format())
        await asyncio.sleep(0.05)
        assert not waiting.done()
        os.write(fd, writer.record(FLAG_TIMED, 100, SECOND_NS))
        assert await asyncio.wait_for(waiting, 2) == CD
    finally:
        os.close(fd)
        await reader.stop()
