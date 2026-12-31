"""Tests for the AudioBuffer class."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import ContentType, MediaType, PlaybackState, StreamType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

import music_assistant.controllers.streams.audio as audio_mod
import music_assistant.controllers.streams.audio_buffer as audio_buffer_mod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import (
    AudioBuffer,
    AudioBufferDiscarded,
    AudioBufferEOF,
    BufferUser,
    _new_buffer,
    _queue_playback_position,
)
from music_assistant.controllers.streams.constants import (
    BUFFER_SIZE_MAP,
    DSD_BUFFER_MAX_BYTES,
    PLAYED_AUDIO_RETENTION,
    RADIO_BUFFER_SIZE,
    REALTIME_COLD_START_BANK,
    SEEK_WAIT_THRESHOLD,
    BufferMode,
    BufferSize,
)
from music_assistant.helpers.ffmpeg import FFMpegStreamInfo
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    current_priority,
    request_priority,
)
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError

# Standard test PCM format: 44100Hz, 16-bit, stereo
TEST_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    sample_rate=44100,
    bit_depth=16,
    channels=2,
)

# One second of silence in the test format
ONE_SECOND_CHUNK = b"\x00" * TEST_PCM_FORMAT.pcm_sample_size


def _make_chunk(value: int = 0) -> bytes:
    """Create a 1-second PCM chunk filled with a byte value."""
    return bytes([value % 256]) * TEST_PCM_FORMAT.pcm_sample_size


async def _make_source(num_chunks: int) -> AsyncGenerator[bytes]:
    """Create an async generator that yields numbered chunks."""
    for i in range(num_chunks):
        yield _make_chunk(i)


def _make_stream_details(
    media_type: MediaType,
    *,
    duration: int | None,
    allow_seek: bool,
    queue_id: str | None = None,
) -> StreamDetails:
    """Build minimal stream details for AudioBuffer.get_buffer tests."""
    return StreamDetails(
        provider="builtin",
        item_id="item-1",
        audio_format=TEST_PCM_FORMAT,
        media_type=media_type,
        stream_type=StreamType.HTTP,
        path="http://example.com/audio.mp3",
        duration=duration,
        can_seek=allow_seek,
        allow_seek=allow_seek,
        queue_id=queue_id,
    )


def _make_mass_for_get_buffer(
    *, queue: Any | None = None
) -> tuple[MagicMock, AsyncMock, list[asyncio.Task[None]]]:
    """Build a minimal mass stub for AudioBuffer.get_buffer tests."""

    def _get_media_stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        return _make_source(1)

    mass = MagicMock()
    mass.config.get_raw_core_config_value.return_value = BufferSize.BALANCED.value
    mass.player_queues.get.return_value = queue
    start_analysis = AsyncMock(return_value=None)
    mass.streams = SimpleNamespace(
        audio_analysis=SimpleNamespace(start_analysis=start_analysis),
        audio=SimpleNamespace(
            get_media_stream=_get_media_stream,
            # these sources are not local files, so they are opened by their path
            open_local_files=AsyncMock(side_effect=lambda _details, paths: (paths, ())),
        ),
    )
    scheduled_tasks: list[asyncio.Task[None]] = []

    def _create_task(coro: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        scheduled_tasks.append(task)
        return task

    mass.create_task.side_effect = _create_task
    return mass, start_analysis, scheduled_tasks


# -- Init and properties --


def test_init_defaults() -> None:
    """AudioBuffer initializes with correct defaults."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    assert buf.pcm_format == TEST_PCM_FORMAT
    assert buf.mode == BufferMode.SEEKABLE
    assert buf.max_size_seconds == BUFFER_SIZE_MAP[BufferSize.BALANCED]
    assert buf.seconds_available == 0
    assert buf.duration_available == 0
    assert not buf.cancelled
    assert not buf.has_error
    assert not buf.ready.is_set()


@pytest.mark.parametrize("sample_rate", [352800, 705600, 1411200, 2822400])
@pytest.mark.parametrize("preset", list(BufferSize))
@pytest.mark.parametrize("allow_seek", [True, False])
async def test_dsd_buffer_retention_is_bounded_by_bytes(
    sample_rate: int, preset: BufferSize, allow_seek: bool
) -> None:
    """High-rate DSD buffers respect both the preset duration and payload budget."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    mass.config.get_raw_core_config_value.return_value = preset
    details = _make_stream_details(MediaType.TRACK, duration=600, allow_seek=allow_seek)
    details.audio_format = AudioFormat(
        content_type=ContentType.DSF, sample_rate=sample_rate, bit_depth=8, channels=2
    )
    buffer, _seek = _new_buffer(mass, details, 0, "test")
    try:
        retained_bytes = buffer.max_size_seconds * buffer.pcm_format.pcm_sample_size
        assert retained_bytes <= DSD_BUFFER_MAX_BYTES[preset]
        assert buffer.max_size_seconds <= (
            BUFFER_SIZE_MAP[preset] if allow_seek else RADIO_BUFFER_SIZE
        )
        assert buffer.pcm_format.sample_rate == sample_rate
        assert buffer.pcm_format.content_type == ContentType.PCM_F32LE
        assert buffer._ready_at_chunk <= buffer.max_size_seconds
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


@pytest.mark.parametrize("seek_position_ms", [0, 1500, 5000])
async def test_dsd_byte_limit_allows_startup_seek_and_continued_playback(
    seek_position_ms: int,
) -> None:
    """A seek beyond retention starts at the source and a full buffer keeps draining."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer(
        queue=SimpleNamespace(crossfade_enabled=True, active=False)
    )
    details = _make_stream_details(
        MediaType.TRACK, duration=600, allow_seek=True, queue_id="queue_a"
    )
    details.audio_format = AudioFormat(
        content_type=ContentType.DSF, sample_rate=352800, bit_depth=8, channels=2
    )
    chunk_size = 352800 * 2 * 4
    source_seeks: list[int] = []

    async def source(
        _details: StreamDetails, _pcm: AudioFormat, *, seek_position: int, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        source_seeks.append(seek_position)
        for index in range(seek_position, seek_position + 6):
            yield bytes([index]) * chunk_size

    mass.streams.audio.get_media_stream = source
    with patch.dict(DSD_BUFFER_MAX_BYTES, {BufferSize.BALANCED: 3 * chunk_size}):
        buffer = await asyncio.wait_for(
            AudioBuffer.get_buffer(mass, details, seek_position_ms, wait_ready=True), timeout=2
        )
    try:
        assert buffer.max_size_seconds == 3
        assert buffer._ready_at_chunk == seek_position_ms // 1000 + 3

        async def consume() -> bytes:
            chunks = []
            async for chunk in buffer.get_raw_stream(seek_position_ms):
                assert buffer.seconds_available <= 3
                chunks.append(chunk)
            return b"".join(chunks)

        result = await asyncio.wait_for(consume(), timeout=2)
        source_seek = seek_position_ms // 1000
        expected = b"".join(
            bytes([index]) * chunk_size for index in range(source_seek, source_seek + 6)
        )
        trim = (seek_position_ms % 1000) * 352800 // 1000 * 2 * 4
        assert source_seeks == [source_seek]
        assert result == expected[trim:]
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


@pytest.mark.asyncio
async def test_realtime_buffer_refuses_a_seek_past_what_it_produced() -> None:
    """
    A realtime source is re-seeked rather than waited for on a forward seek.

    Such a source hands its audio over at playback pace, so covering the gap
    costs exactly the gap; a fresh producer starts at the position right away.
    """
    live = AudioBuffer(TEST_PCM_FORMAT, is_realtime=True)
    recorded = AudioBuffer(TEST_PCM_FORMAT)
    for buf in (live, recorded):
        await buf._put(ONE_SECOND_CHUNK)

    # already produced, so both serve it from what they hold
    assert live.is_valid(0)
    assert recorded.is_valid(0)

    # a second past the head: the recorded source catches up, the live one cannot
    assert not live.is_valid(2000)
    assert recorded.is_valid(2000)
    assert not recorded.is_valid((SEEK_WAIT_THRESHOLD + 2) * 1000)


@pytest.mark.asyncio
async def test_realtime_buffer_stays_valid_before_it_holds_anything() -> None:
    """A buffer that has not produced its first second yet is still the right one."""
    live = AudioBuffer(TEST_PCM_FORMAT, is_realtime=True)

    assert live.is_valid(0)


@pytest.mark.asyncio
async def test_realtime_buffer_serves_the_position_it_was_seeded_at() -> None:
    """A buffer built for a seek answers for that position before it holds anything."""
    live = AudioBuffer(TEST_PCM_FORMAT, is_realtime=True)
    live._discarded_chunks = 65

    assert live.is_valid(65000)
    assert live.is_valid(65999)
    # before its own start, and past the second it is about to produce
    assert not live.is_valid(64000)
    assert not live.is_valid(66000)

    await live._put(ONE_SECOND_CHUNK)

    assert live.is_valid(66000)
    assert not live.is_valid(67000)


@pytest.mark.asyncio
async def test_a_buffer_is_playable_once_its_source_delivered_audio() -> None:
    """A buffer whose source still waits to start (for its stream slot) is valid, not playable."""
    live = AudioBuffer(TEST_PCM_FORMAT, is_realtime=True)
    assert live.is_valid(0)
    playable = [live.is_playable]

    await live._put(ONE_SECOND_CHUNK)
    playable.append(live.is_playable)

    await live.clear()
    playable.append(live.is_playable)
    assert playable == [False, True, False]


def test_init_minimal_buffer() -> None:
    """AudioBuffer with MINIMAL preset has correct max size."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    assert buf.max_size_seconds == BUFFER_SIZE_MAP[BufferSize.MINIMAL]


def test_init_rolling_mode() -> None:
    """ROLLING mode uses radio buffer size regardless of preset."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MAXIMUM, mode=BufferMode.ROLLING)
    assert buf.max_size_seconds == RADIO_BUFFER_SIZE


# -- Put and get --


async def test_duration_available_uses_exact_resident_byte_count() -> None:
    """A partial EOF chunk contributes its exact PCM duration."""
    audio_buffer = AudioBuffer(TEST_PCM_FORMAT)
    await audio_buffer._put(ONE_SECOND_CHUNK)
    await audio_buffer._put(ONE_SECOND_CHUNK[: len(ONE_SECOND_CHUNK) // 2])

    assert audio_buffer.seconds_available == 2
    assert audio_buffer.duration_available == 1.5


def test_has_readers_counts_who_reads_but_not_who_only_waits() -> None:
    """A party waiting for the audio to arrive is no reader, and a released one no longer reads."""
    audio_buffer = AudioBuffer(TEST_PCM_FORMAT)
    reader = BufferUser("stream")
    BufferUser("prefetch", reads=False).attach(audio_buffer)
    read_by: list[bool] = [audio_buffer.has_readers]
    reader.attach(audio_buffer)
    read_by.append(audio_buffer.has_readers)
    reader.release()
    read_by.append(audio_buffer.has_readers)
    assert read_by == [False, True, False]


@pytest.mark.asyncio
async def test_put_and_get() -> None:
    """Basic put/get cycle works correctly."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    await buf._put(ONE_SECOND_CHUNK)
    result = await buf._get(chunk_number=0)
    assert result == ONE_SECOND_CHUNK


@pytest.mark.asyncio
async def test_put_sets_ready_default_threshold() -> None:
    """Ready event is set after 1 chunk with default threshold."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    assert not buf.ready.is_set()
    await buf._put(ONE_SECOND_CHUNK)
    assert buf.ready.is_set()


@pytest.mark.asyncio
async def test_put_sets_ready_custom_threshold() -> None:
    """Ready event is set after ready_threshold chunks are buffered."""
    buf = AudioBuffer(TEST_PCM_FORMAT, ready_threshold=3)
    assert not buf.ready.is_set()
    await buf._put(ONE_SECOND_CHUNK)
    assert not buf.ready.is_set()
    await buf._put(ONE_SECOND_CHUNK)
    assert not buf.ready.is_set()
    await buf._put(ONE_SECOND_CHUNK)
    assert buf.ready.is_set()


@pytest.mark.asyncio
async def test_eof_sets_ready_below_threshold() -> None:
    """EOF sets ready even when fewer than threshold chunks are buffered."""
    buf = AudioBuffer(TEST_PCM_FORMAT, ready_threshold=5)
    await buf._put(ONE_SECOND_CHUNK)
    assert not buf.ready.is_set()
    await buf._set_eof()
    assert buf.ready.is_set()


@pytest.mark.asyncio
async def test_get_waits_for_data() -> None:
    """Get waits until data is available."""
    buf = AudioBuffer(TEST_PCM_FORMAT)

    async def _delayed_put() -> None:
        await asyncio.sleep(0.05)
        await buf._put(ONE_SECOND_CHUNK)

    asyncio.get_event_loop().create_task(_delayed_put())
    result = await buf._get(chunk_number=0)
    assert result == ONE_SECOND_CHUNK


@pytest.mark.asyncio
async def test_get_raises_on_eof() -> None:
    """Get raises AudioBufferEOF when EOF is set and chunk not available."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    await buf._set_eof()
    with pytest.raises(AudioBufferEOF):
        await buf._get(chunk_number=0)


@pytest.mark.asyncio
async def test_get_after_cancel() -> None:
    """Get raises AudioBufferEOF when buffer is cleared."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    await buf._put(ONE_SECOND_CHUNK)
    await buf.clear()
    with pytest.raises(AudioBufferEOF):
        await buf._get(chunk_number=0)


# -- Fill and stream --


@pytest.mark.asyncio
async def test_fill_and_raw_stream() -> None:
    """Fill from async generator and iterate via get_raw_stream."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_make_source(5), source_name="test")

    # wait for fill to complete
    await asyncio.sleep(0.1)

    chunks = []
    async for chunk in buf.get_raw_stream():
        chunks.append(chunk)

    assert len(chunks) == 5
    # verify chunk content matches what we generated
    for i, chunk in enumerate(chunks):
        assert chunk == _make_chunk(i)


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_fill_sets_eof() -> None:
    """Fill sets EOF when the source generator completes."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_make_source(3), source_name="test")
    await asyncio.sleep(0.1)
    assert buf._eof_received


@pytest.mark.asyncio
async def test_fill_reads_the_source_with_playback_priority() -> None:
    """The producer reads its source with playback priority, the caller keeps its own."""
    seen: list[RequestPriority] = []

    async def _source() -> AsyncGenerator[bytes]:
        seen.append(current_priority())
        yield _make_chunk(0)

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    with request_priority(RequestPriority.NORMAL):
        buf.fill(_source(), source_name="test")
        assert current_priority() is RequestPriority.NORMAL
    await asyncio.sleep(0.1)

    assert seen == [RequestPriority.HIGH]


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_fill_reports_completion_only_on_a_clean_eof() -> None:
    """on_complete fires when the source delivered everything, never on a failure."""
    completed: list[str] = []

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_make_source(2), source_name="test", on_complete=lambda: completed.append("clean"))
    await asyncio.sleep(0.1)
    assert buf._eof_received
    assert completed == ["clean"]

    async def _failing_source() -> AsyncGenerator[bytes]:
        yield ONE_SECOND_CHUNK
        msg = "test error"
        raise RuntimeError(msg)

    failing = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    failing.fill(
        _failing_source(), source_name="test", on_complete=lambda: completed.append("failed")
    )
    await asyncio.sleep(0.1)
    assert completed == ["clean"]


@pytest.mark.asyncio
async def test_fill_does_not_report_completion_on_cancellation() -> None:
    """A cancelled fill never claims its source delivered everything."""
    completed: list[str] = []

    async def _endless_source() -> AsyncGenerator[bytes]:
        while True:
            yield ONE_SECOND_CHUNK

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_endless_source(), source_name="test", on_complete=lambda: completed.append("x"))
    await asyncio.sleep(0.05)
    await buf.clear()
    assert completed == []


@pytest.mark.asyncio
async def test_fill_error_propagation() -> None:
    """When the source errors after producing data, valid chunks are still delivered."""

    async def _failing_source() -> AsyncGenerator[bytes]:
        yield ONE_SECOND_CHUNK
        msg = "test error"
        raise RuntimeError(msg)

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_failing_source(), source_name="test")
    await asyncio.sleep(0.1)

    assert buf.has_error

    # consumer should receive the valid chunk before the source error surfaces.
    result: list[bytes] = []

    async def _consume() -> None:
        async for chunk in buf.get_raw_stream():
            result.append(chunk)

    with pytest.raises(RuntimeError, match="test error"):
        await _consume()
    assert result == [ONE_SECOND_CHUNK]


@pytest.mark.asyncio
async def test_fill_error_surfaces_to_analysis_reader() -> None:
    """An aborted source raises its error to the analysis reader instead of a clean EOF."""

    async def _failing_source() -> AsyncGenerator[bytes]:
        yield ONE_SECOND_CHUNK
        msg = "test error"
        raise RuntimeError(msg)

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_failing_source(), source_name="test")

    # buffered chunks are still delivered before the error surfaces
    assert await buf.read_chunk_for_analysis(0) == ONE_SECOND_CHUNK
    with pytest.raises(RuntimeError, match="test error"):
        await buf.read_chunk_for_analysis(1)


@pytest.mark.asyncio
async def test_fill_error_no_data() -> None:
    """When the source errors without producing any data, the error propagates."""

    async def _failing_source() -> AsyncGenerator[bytes]:
        msg = "test error"
        raise RuntimeError(msg)
        yield  # type: ignore[unreachable]

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_failing_source(), source_name="test")
    await asyncio.sleep(0.1)

    assert buf.has_error

    async def _consume() -> list[bytes]:
        result = []
        async for chunk in buf.get_raw_stream():
            result.append(chunk)
        return result

    with pytest.raises(RuntimeError, match="test error"):
        await _consume()


async def _silent_source() -> AsyncGenerator[bytes]:
    """Create an async generator that never delivers audio."""
    await asyncio.sleep(10)
    yield ONE_SECOND_CHUNK


@pytest.mark.asyncio
async def test_logs_time_to_first_playable_audio(caplog: pytest.LogCaptureFixture) -> None:
    """A buffer reports how long its first playable audio took."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    with caplog.at_level(logging.DEBUG, logger="music_assistant.audio_buffer"):
        buf.fill(_make_source(2), source_name="test://item")
        await buf.ready.wait()

    assert "test://item became ready after" in caplog.text


@pytest.mark.asyncio
async def test_logs_time_to_ready_for_a_stream_below_its_threshold(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stream that ends before reaching its ready threshold still reports its startup time."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL, ready_threshold=8)
    with caplog.at_level(logging.DEBUG, logger="music_assistant.audio_buffer"):
        buf.fill(_make_source(2), source_name="test://short")
        await buf.ready.wait()

    assert "test://short became ready after" in caplog.text


@pytest.mark.asyncio
async def test_empty_stream_is_not_reported_as_ready(caplog: pytest.LogCaptureFixture) -> None:
    """A source that ends without delivering audio never became playable."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    with caplog.at_level(logging.DEBUG, logger="music_assistant.audio_buffer"):
        buf.fill(_make_source(0), source_name="test://empty")
        await buf.ready.wait()

    assert "became ready after" not in caplog.text


@pytest.mark.asyncio
async def test_failed_stream_below_threshold_is_not_reported_as_ready(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A source that fails before reaching its threshold never became playable."""

    async def _failing_source() -> AsyncGenerator[bytes]:
        yield ONE_SECOND_CHUNK
        msg = "test error"
        raise RuntimeError(msg)

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL, ready_threshold=8)
    with caplog.at_level(logging.DEBUG, logger="music_assistant.audio_buffer"):
        buf.fill(_failing_source(), source_name="test://failing")
        await buf.ready.wait()

    assert "became ready after" not in caplog.text


@pytest.mark.asyncio
async def test_ready_timeout_reports_the_wait(caplog: pytest.LogCaptureFixture) -> None:
    """The readiness deadline reports the caller, provider and how much audio arrived."""
    streamdetails = _make_stream_details(MediaType.TRACK, duration=100, allow_seek=True)
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    streamdetails.buffer = buf
    buf.fill(_silent_source(), source_name=streamdetails.uri)

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(AudioError, match="Timeout waiting for audio data"),
    ):
        await buf._wait_until_ready(streamdetails, 0.05, "get_buffer[prepare]")

    assert "get_buffer[prepare]: Gave up on builtin" in caplog.text
    assert ", 0s buffered" in caplog.text
    assert streamdetails.buffer is None


@pytest.mark.asyncio
async def test_ready_timeout_stays_quiet_for_a_released_buffer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A buffer released to free a stream slot is not reported as a provider stall."""
    streamdetails = _make_stream_details(MediaType.TRACK, duration=100, allow_seek=True)
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    streamdetails.buffer = buf
    buf.fill(_silent_source(), source_name=streamdetails.uri)

    with caplog.at_level(logging.WARNING):
        waiter = asyncio.create_task(
            buf._wait_until_ready(streamdetails, 0.05, "get_buffer[prepare_next]")
        )
        await asyncio.sleep(0)
        await buf.clear()
        with pytest.raises(AudioError, match="Timeout waiting for audio data"):
            await waiter

    assert "Gave up on" not in caplog.text


@pytest.mark.asyncio
async def test_ready_timeout_stays_quiet_while_the_source_is_finalizing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A release is not reported as a stall while the source is still cleaning up."""
    finalized = asyncio.Event()

    async def _slow_to_finalize_source() -> AsyncGenerator[bytes]:
        try:
            await asyncio.sleep(10)
            yield ONE_SECOND_CHUNK
        finally:
            await finalized.wait()

    streamdetails = _make_stream_details(MediaType.TRACK, duration=100, allow_seek=True)
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    streamdetails.buffer = buf
    buf.fill(_slow_to_finalize_source(), source_name=streamdetails.uri)

    with caplog.at_level(logging.WARNING):
        waiter = asyncio.create_task(
            buf._wait_until_ready(streamdetails, 0.05, "get_buffer[prepare_next]")
        )
        await asyncio.sleep(0)
        assert buf._producer_task is not None
        buf._producer_task.cancel()
        # the deadline expires while the source is still inside its cleanup
        await asyncio.sleep(0.1)
        finalized.set()
        with pytest.raises(AudioError, match="Timeout waiting for audio data"):
            await waiter

    assert "Gave up on" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", [MediaType.SOUND_EFFECT, MediaType.AUDIO_SOURCE])
async def test_get_buffer_skips_analysis_for_non_analyzed_types(media_type: MediaType) -> None:
    """get_buffer skips audio analysis for sound effects and audio sources."""
    mass, start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    streamdetails = _make_stream_details(
        media_type,
        duration=30 if media_type == MediaType.SOUND_EFFECT else None,
        allow_seek=media_type == MediaType.SOUND_EFFECT,
    )

    buffer = await AudioBuffer.get_buffer(mass, streamdetails, reason="test")

    assert scheduled_tasks == []
    start_analysis.assert_not_called()
    await buffer.clear()


@pytest.mark.asyncio
async def test_get_buffer_signals_when_the_fill_completes() -> None:
    """The completion callback runs once the source has delivered all of its audio."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    streamdetails = _make_stream_details(
        MediaType.TRACK, duration=180, allow_seek=True, queue_id="queue_a"
    )
    on_complete = MagicMock()

    buffer = await AudioBuffer.get_buffer(
        mass, streamdetails, reason="test", on_complete=on_complete
    )
    await asyncio.sleep(0.1)

    assert buffer.eof
    on_complete.assert_called_once_with()
    # the buffer itself leaves the reaction to the caller
    mass.player_queues.prepare_next_audio_buffer.assert_not_called()
    await asyncio.gather(*scheduled_tasks)
    await buffer.clear()


@pytest.mark.asyncio
async def test_get_buffer_fills_without_a_completion_callback() -> None:
    """A caller that needs no completion signal gets a fully filled buffer all the same."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    streamdetails = _make_stream_details(
        MediaType.TRACK, duration=180, allow_seek=True, queue_id="queue_a"
    )
    streamdetails.is_realtime = True

    buffer = await AudioBuffer.get_buffer(mass, streamdetails, reason="test")
    await asyncio.sleep(0.1)

    assert buffer.eof
    assert not buffer.has_error
    await asyncio.gather(*scheduled_tasks)
    await buffer.clear()


@pytest.mark.asyncio
async def test_get_buffer_still_starts_analysis_for_track() -> None:
    """get_buffer still schedules audio analysis for tracks."""
    mass, start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    streamdetails = _make_stream_details(MediaType.TRACK, duration=180, allow_seek=True)

    buffer = await AudioBuffer.get_buffer(mass, streamdetails, reason="test")

    assert len(scheduled_tasks) == 1
    await asyncio.gather(*scheduled_tasks)
    start_analysis.assert_awaited_once()
    await buffer.clear()


@pytest.mark.parametrize(
    ("media_type", "analyzed"),
    [
        (MediaType.PODCAST_EPISODE, True),
        (MediaType.AUDIOBOOK, True),
        (MediaType.RADIO, True),
        (MediaType.TRACK, False),
    ],
)
async def test_get_buffer_analyses_a_start_in_the_middle_only_for_radio_and_spoken_word(
    media_type: MediaType, analyzed: bool
) -> None:
    """Radio, episodes and audiobooks are analysed from any start; a track only from its start."""
    mass, start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    streamdetails = _make_stream_details(media_type, duration=3600, allow_seek=True)

    buffer = await AudioBuffer.get_buffer(mass, streamdetails, 1_800_000, reason="test")
    try:
        await asyncio.gather(*scheduled_tasks)
        assert start_analysis.await_count == int(analyzed)
    finally:
        await buffer.clear()


@pytest.mark.parametrize(
    ("reason", "seek_position_ms", "slots", "expected"),
    [
        ("prepare", 264_000, 1, REALTIME_COLD_START_BANK),
        ("prepare", 0, 1, 1),
        ("prepare_next", 264_000, 1, 1),
        ("streaming", 264_000, 1, 1),
        ("prepare", 264_000, 3, 1),
    ],
)
async def test_realtime_session_start_banks_a_lead_for_a_short_first_item(
    reason: str, seek_position_ms: int, slots: int, expected: int
) -> None:
    """
    Only a session start on a single-slot realtime item with little left to play banks a lead.

    A full first track builds its own lead before the first boundary, a boundary preload
    never banks because the source's slot is still held by the playing item, and a source
    with spare slots prewarms its next item so its boundary has no gap to bridge.
    """
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = slots
    mass.get_provider = MagicMock(return_value=provider)
    streamdetails = _make_stream_details(MediaType.TRACK, duration=289, allow_seek=True)
    streamdetails.is_realtime = True

    buffer = await AudioBuffer.get_buffer(mass, streamdetails, seek_position_ms, reason=reason)
    try:
        assert buffer._ready_at_chunk == seek_position_ms // 1000 + expected
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


async def test_cold_start_bank_is_realtime_only() -> None:
    """A source that fills the buffer faster than playback needs no bank at all."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    streamdetails = _make_stream_details(MediaType.TRACK, duration=289, allow_seek=True)

    buffer = await AudioBuffer.get_buffer(mass, streamdetails, 264_000, reason="prepare")
    try:
        assert buffer._ready_at_chunk == 264 + 2
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


@pytest.mark.asyncio
async def test_get_buffer_sound_effect_uses_default_ready_threshold_without_crossfade() -> None:
    """Sound effects should not use the larger crossfade buffering threshold."""
    mass, start_analysis, scheduled_tasks = _make_mass_for_get_buffer(
        queue=SimpleNamespace(crossfade_enabled=True)
    )
    streamdetails = _make_stream_details(
        MediaType.SOUND_EFFECT,
        duration=30,
        allow_seek=True,
        queue_id="queue-1",
    )

    buffer = await AudioBuffer.get_buffer(mass, streamdetails, reason="test")

    assert buffer._ready_at_chunk == 2
    assert scheduled_tasks == []
    start_analysis.assert_not_called()
    await buffer.clear()


@pytest.mark.parametrize(
    ("max_concurrent_streams", "has_free_slot", "expect_released"),
    [(1, False, True), (1, True, False), (None, True, False)],
    ids=["slot_limited_saturated", "slot_limited_with_free_slot", "unlimited"],
)
@pytest.mark.asyncio
async def test_get_buffer_releases_a_slot_limited_producer_before_replacing_it(
    max_concurrent_streams: int | None, has_free_slot: bool, expect_released: bool
) -> None:
    """The superseded producer only gives up its slot when the provider has none to spare."""
    mass, _start_analysis, _scheduled_tasks = _make_mass_for_get_buffer()
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = max_concurrent_streams
    provider.has_available_stream_slot = has_free_slot
    mass.get_provider.return_value = provider
    streamdetails = _make_stream_details(MediaType.TRACK, duration=600, allow_seek=True)
    blocked = asyncio.Event()

    async def _never_ending_source() -> AsyncGenerator[bytes]:
        yield _make_chunk(0)
        await blocked.wait()

    stale_buffer = AudioBuffer(TEST_PCM_FORMAT)
    stale_buffer.fill(_never_ending_source())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    streamdetails.buffer = stale_buffer
    # the producer is still charging a source slot
    assert stale_buffer.is_buffering

    # a forward seek far past the buffered window can not be served by this buffer
    assert not stale_buffer.is_valid((SEEK_WAIT_THRESHOLD + 60) * 1000)
    replacement = await AudioBuffer.get_buffer(
        mass,
        streamdetails,
        seek_position_ms=(SEEK_WAIT_THRESHOLD + 60) * 1000,
        reason="test",
    )

    assert replacement is not stale_buffer
    assert stale_buffer.cancelled is expect_released
    assert stale_buffer.is_buffering is not expect_released
    blocked.set()
    await stale_buffer.clear()
    await replacement.clear()


@pytest.mark.asyncio
async def test_get_buffer_replaces_a_live_buffer_on_a_short_forward_seek() -> None:
    """A live source is restarted at the position rather than waited out."""
    mass, _start_analysis, _scheduled_tasks = _make_mass_for_get_buffer()
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = None
    provider.has_available_stream_slot = True
    mass.get_provider.return_value = provider
    streamdetails = _make_stream_details(MediaType.TRACK, duration=600, allow_seek=True)
    streamdetails.is_realtime = True
    blocked = asyncio.Event()

    async def _never_ending_source() -> AsyncGenerator[bytes]:
        yield _make_chunk(0)
        await blocked.wait()

    live_buffer = AudioBuffer(TEST_PCM_FORMAT, is_realtime=True)
    live_buffer.fill(_never_ending_source())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    streamdetails.buffer = live_buffer

    # well inside the span a recorded source would have been waited out for
    replacement = await AudioBuffer.get_buffer(
        mass, streamdetails, seek_position_ms=5000, reason="test"
    )

    assert replacement is not live_buffer
    # the replacement carries the flag on, and starts at the position asked for
    assert replacement.is_realtime
    assert replacement._discarded_chunks == 5
    blocked.set()
    await live_buffer.clear()
    await replacement.clear()


@pytest.mark.asyncio
async def test_fill_closes_source_on_cancel() -> None:
    """The source generator is finalized immediately when the fill task is cancelled."""
    source_closed = asyncio.Event()

    async def _endless_source() -> AsyncGenerator[bytes]:
        try:
            while True:
                yield ONE_SECOND_CHUNK
        finally:
            source_closed.set()

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_endless_source(), source_name="test")
    # let the fill task run until it blocks on the full buffer
    await asyncio.sleep(0.1)

    # clear() cancels the fill task, which must close the source generator
    await buf.clear()
    await asyncio.wait_for(source_closed.wait(), timeout=1)


# -- Seek and is_valid --


@pytest.mark.asyncio
async def test_is_valid_basic() -> None:
    """is_valid returns True for buffered positions."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    for _ in range(10):
        await buf._put(ONE_SECOND_CHUNK)

    assert buf.is_valid(seek_position_ms=0)
    assert buf.is_valid(seek_position_ms=5000)
    assert buf.is_valid(seek_position_ms=9000)


@pytest.mark.asyncio
async def test_is_valid_cancelled() -> None:
    """is_valid returns False for cancelled buffer."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    await buf._put(ONE_SECOND_CHUNK)
    await buf.clear()
    assert not buf.is_valid()


@pytest.mark.asyncio
async def test_is_valid_seek_ahead_within_threshold() -> None:
    """is_valid returns True when seek is within SEEK_WAIT_THRESHOLD of buffered data."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    for _ in range(10):
        await buf._put(ONE_SECOND_CHUNK)

    # 10 chunks buffered, seek to 10+SEEK_WAIT_THRESHOLD seconds should be valid
    seek_ms = (10 + SEEK_WAIT_THRESHOLD) * 1000
    assert buf.is_valid(seek_position_ms=seek_ms)


@pytest.mark.asyncio
async def test_is_valid_seek_ahead_beyond_threshold() -> None:
    """is_valid returns False when seek is beyond SEEK_WAIT_THRESHOLD."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    for _ in range(10):
        await buf._put(ONE_SECOND_CHUNK)

    seek_ms = (10 + SEEK_WAIT_THRESHOLD + 1) * 1000
    assert not buf.is_valid(seek_position_ms=seek_ms)


@pytest.mark.asyncio
async def test_is_valid_with_eof() -> None:
    """is_valid returns True for any position when EOF is received."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    for _ in range(5):
        await buf._put(ONE_SECOND_CHUNK)
    await buf._set_eof()

    # even beyond buffered data, is_valid returns True with EOF
    assert buf.is_valid(seek_position_ms=100_000)


@pytest.mark.asyncio
async def test_seek_in_raw_stream() -> None:
    """get_raw_stream with seek_position_ms skips to correct chunk."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_make_source(10), source_name="test")
    await asyncio.sleep(0.1)

    chunks = []
    async for chunk in buf.get_raw_stream(seek_position_ms=5000):
        chunks.append(chunk)

    assert len(chunks) == 5
    # first chunk should be chunk #5
    assert chunks[0] == _make_chunk(5)


async def test_exact_raw_seek_preserves_millisecond_position() -> None:
    """Crossfade continuation does not round its media-time resume backward."""
    audio_buffer = AudioBuffer(TEST_PCM_FORMAT)
    await audio_buffer._put(ONE_SECOND_CHUNK)
    await audio_buffer._set_eof()

    regular_stream = audio_buffer.get_raw_stream(seek_position_ms=250)
    exact_stream = audio_buffer.get_raw_stream(seek_position_ms=250, exact_seek=True)
    regular_chunk = await anext(regular_stream)
    exact_chunk = await anext(exact_stream)
    await regular_stream.aclose()
    await exact_stream.aclose()

    assert len(regular_chunk) == int(len(ONE_SECOND_CHUNK) * 0.8)
    assert len(exact_chunk) == int(len(ONE_SECOND_CHUNK) * 0.75)


# -- Analysis reader (read_chunk_for_analysis) --


@pytest.mark.asyncio
async def test_read_chunk_for_analysis_returns_buffered_chunk() -> None:
    """A passive reader gets a retained chunk without discarding it."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    await buf._put(_make_chunk(0))
    await buf._put(_make_chunk(1))

    assert await buf.read_chunk_for_analysis(0) == _make_chunk(0)
    assert await buf.read_chunk_for_analysis(1) == _make_chunk(1)
    # Reading must not have discarded anything — both chunks are still buffered.
    assert buf.seconds_available == 2
    assert buf.first_buffered_chunk == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_read_chunk_for_analysis_waits_then_returns() -> None:
    """A reader ahead of the filled position waits until the chunk is produced."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    reader = asyncio.ensure_future(buf.read_chunk_for_analysis(0))
    await asyncio.sleep(0.05)
    assert not reader.done()  # nothing buffered yet

    await buf._put(_make_chunk(0))
    assert await asyncio.wait_for(reader, timeout=1.0) == _make_chunk(0)


@pytest.mark.asyncio
async def test_read_chunk_for_analysis_raises_eof_past_end() -> None:
    """Reading past the last chunk of an ended stream raises AudioBufferEOF."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    await buf._put(_make_chunk(0))
    await buf._set_eof()

    assert await buf.read_chunk_for_analysis(0) == _make_chunk(0)
    with pytest.raises(AudioBufferEOF):
        await buf.read_chunk_for_analysis(1)


@pytest.mark.asyncio
async def test_read_chunk_for_analysis_raises_discarded_when_evicted() -> None:
    """Requesting a chunk that has been evicted from the window raises AudioBufferDiscarded."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    await buf._put(_make_chunk(0))
    # Simulate the window sliding past chunk 0.
    buf._chunks.popleft()
    buf._discarded_chunks += 1
    assert buf.first_buffered_chunk == 1

    with pytest.raises(AudioBufferDiscarded):
        await buf.read_chunk_for_analysis(0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_read_chunk_for_analysis_raises_discarded_on_clear() -> None:
    """A reader blocked on a torn-down buffer is released with AudioBufferDiscarded."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    reader = asyncio.ensure_future(buf.read_chunk_for_analysis(0))
    await asyncio.sleep(0.05)
    await buf.clear()
    with pytest.raises(AudioBufferDiscarded):
        await asyncio.wait_for(reader, timeout=1.0)


@pytest.mark.asyncio
async def test_read_chunk_for_analysis_serves_what_a_live_stream_handed_out_last() -> None:
    """A station keeps no played audio, except the last seconds its next start takes."""
    buf = AudioBuffer(
        TEST_PCM_FORMAT, mode=BufferMode.ROLLING, ready_threshold=2, is_live_stream=True
    )
    for number in range(6):
        await buf._put(_make_chunk(number))
    async with aclosing(buf.get_raw_stream()) as stream:
        for _ in range(4):
            await anext(stream)

        assert buf.first_buffered_chunk == 4
        assert buf.first_readable_chunk == 2
        for number in range(2, 6):
            assert await buf.read_chunk_for_analysis(number) == _make_chunk(number)
        with pytest.raises(AudioBufferDiscarded):
            await buf.read_chunk_for_analysis(1)
        # it took nothing away from playback
        assert await anext(stream) == _make_chunk(4)
    await buf.clear()


@pytest.mark.asyncio
async def test_reader_start_tells_where_the_last_playback_reader_joined() -> None:
    """A station goes on in its buffer, so a player that asks again starts later in it."""
    buf = AudioBuffer(
        TEST_PCM_FORMAT, mode=BufferMode.ROLLING, ready_threshold=2, is_live_stream=True
    )
    for number in range(8):
        await buf._put(_make_chunk(number))
    async with aclosing(buf.get_raw_stream()) as stream:
        for _ in range(5):
            await anext(stream)
        assert buf.reader_start == 0

    async with aclosing(buf.get_raw_stream()) as stream:
        assert await anext(stream) == _make_chunk(3)
        assert buf.reader_start == 3
        await anext(stream)
        assert buf.reader_start == 3
    await buf.clear()


# -- Buffer size limits --


@pytest.mark.asyncio
async def test_rolling_buffer_fifo() -> None:
    """ROLLING mode works as a FIFO — get pops the oldest chunk."""
    buf = AudioBuffer(TEST_PCM_FORMAT, mode=BufferMode.ROLLING)

    for i in range(5):
        await buf._put(_make_chunk(i))

    assert buf.seconds_available == 5

    # get pops the oldest chunk and frees space
    result = await buf._get(chunk_number=0)
    assert result == _make_chunk(0)
    assert buf.seconds_available == 4
    assert buf._discarded_chunks == 1

    # next get returns the next chunk
    result = await buf._get(chunk_number=1)
    assert result == _make_chunk(1)
    assert buf.seconds_available == 3
    assert buf._discarded_chunks == 2


@pytest.mark.asyncio
async def test_rolling_buffer_drained_surfaces_producer_error() -> None:
    """A drained rolling buffer raises the producer error instead of a clean EOF."""

    async def _failing_source() -> AsyncGenerator[bytes]:
        yield ONE_SECOND_CHUNK
        msg = "test error"
        raise RuntimeError(msg)

    buf = AudioBuffer(TEST_PCM_FORMAT, mode=BufferMode.ROLLING)
    buf.fill(_failing_source(), source_name="test")
    while not buf.has_error:
        await asyncio.sleep(0.01)

    # the buffered chunk is still delivered before the error surfaces
    assert await buf._get() == ONE_SECOND_CHUNK
    with pytest.raises(RuntimeError, match="test error"):
        await buf._get()


@pytest.mark.parametrize(
    ("media_type", "duration", "joined_where_it_is"),
    [(MediaType.RADIO, None, True), (MediaType.TRACK, 300, False)],
    ids=["radio_station", "track_that_can_not_seek"],
)
@pytest.mark.asyncio
async def test_get_buffer_after_a_reader_took_the_start_of_a_rolling_buffer(
    media_type: MediaType, duration: int | None, joined_where_it_is: bool
) -> None:
    """A station is joined with what its last reader took, an item with a start is opened again."""
    opened = 0

    async def _endless_source() -> AsyncGenerator[bytes]:
        nonlocal opened
        opened += 1
        chunk_number = 0
        while True:
            yield _make_chunk(chunk_number)
            chunk_number += 1

    mass, _start_analysis, _scheduled_tasks = _make_mass_for_get_buffer()
    mass.streams.audio.get_media_stream = lambda *_args, **_kwargs: _endless_source()
    streamdetails = _make_stream_details(media_type, duration=duration, allow_seek=False)
    first = await AudioBuffer.get_buffer(mass, streamdetails, wait_ready=True, reason="test")
    # a player that asks twice at the start (a Sonos does) drops its first request
    async with aclosing(first.get_raw_stream()) as stream:
        assert [await anext(stream) for _ in range(5)] == [_make_chunk(n) for n in range(5)]

    second = await AudioBuffer.get_buffer(mass, streamdetails, wait_ready=True, reason="test")

    assert (second is first) is joined_where_it_is
    assert opened == (1 if joined_where_it_is else 2)
    async with aclosing(second.get_raw_stream()) as stream:
        # the station starts with its two seconds of reserve again
        first_chunk = 3 if joined_where_it_is else 0
        assert [await anext(stream) for _ in range(4)] == [
            _make_chunk(first_chunk + n) for n in range(4)
        ]
    await first.clear()
    await second.clear()


@pytest.mark.asyncio
async def test_get_buffer_opens_a_station_again_while_another_request_reads_it() -> None:
    """A request for a station that another request still reads gets a buffer of its own."""
    opened = 0

    async def _endless_source() -> AsyncGenerator[bytes]:
        nonlocal opened
        opened += 1
        while True:
            yield ONE_SECOND_CHUNK

    mass, _start_analysis, _scheduled_tasks = _make_mass_for_get_buffer()
    mass.streams.audio.get_media_stream = lambda *_args, **_kwargs: _endless_source()
    streamdetails = _make_stream_details(MediaType.RADIO, duration=None, allow_seek=False)
    first = await AudioBuffer.get_buffer(mass, streamdetails, wait_ready=True, reason="test")
    async with aclosing(first.get_raw_stream()) as stream:
        await anext(stream)
        second = await AudioBuffer.get_buffer(mass, streamdetails, wait_ready=True, reason="test")

    assert second is not first
    assert opened == 2
    await first.clear()
    await second.clear()


@pytest.mark.asyncio
async def test_live_stream_is_not_joined_once_its_source_ended() -> None:
    """A station whose source ended is opened again rather than joined."""
    buf = AudioBuffer(TEST_PCM_FORMAT, mode=BufferMode.ROLLING, is_live_stream=True)
    await buf._put(ONE_SECOND_CHUNK)
    await buf._get()
    assert buf.is_valid(0)

    await buf._set_eof()

    assert not buf.is_valid(0)


@pytest.mark.asyncio
async def test_seekable_buffer_backpressure() -> None:
    """SEEKABLE mode waits on put when full until playback moves past the retained audio."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    max_size = buf.max_size_seconds
    retain = buf._retain_seconds

    buf.fill(_make_source(max_size + 5), source_name="test")
    async with asyncio.timeout(5):
        async with buf._data_available:
            await buf._data_available.wait_for(lambda: buf.seconds_available == max_size)

    # reading within the retained seconds leaves the producer waiting
    assert await buf._get(chunk_number=retain) == _make_chunk(retain)
    await asyncio.sleep(0.05)
    assert buf._discarded_chunks == 0
    assert buf.seconds_available == max_size

    # one second further lets the producer evict the oldest chunk and add one
    assert await buf._get(chunk_number=retain + 1) == _make_chunk(retain + 1)
    async with asyncio.timeout(5):
        async with buf._data_available:
            await buf._data_available.wait_for(lambda: buf._discarded_chunks == 1)
    assert buf.seconds_available == max_size


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "read_before_it_plays"), [(BufferMode.SEEKABLE, 12), (BufferMode.ROLLING, 0)]
)
async def test_a_read_ahead_of_playback_leaves_its_start_in_the_buffer(
    mode: BufferMode, read_before_it_plays: int
) -> None:
    """A read ahead of a full buffer waits where it would lose its start, until it plays."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL, mode=mode)
    length = buf.max_size_seconds + 30
    buf.fill(_make_source(length), source_name="test")
    playing = asyncio.Event()
    received: list[bytes] = []

    async def _read_ahead() -> None:
        async for chunk in buf.get_raw_stream(playing=playing):
            received.append(chunk)

    async with asyncio.timeout(5):
        await buf.filled_up.wait()
        reading = asyncio.create_task(_read_ahead())
        while len(received) < read_before_it_plays:
            await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    assert len(received) == read_before_it_plays
    assert buf.is_valid(0)

    playing.set()
    await asyncio.wait_for(reading, 5)
    assert received == [_make_chunk(number) for number in range(length)]


@pytest.mark.asyncio
async def test_a_source_is_paced_by_playback_once_it_had_to_wait_for_room() -> None:
    """A source that fits in its buffer is not; one that filled it up stays so as it is read."""
    assert AudioBuffer(TEST_PCM_FORMAT, is_realtime=True).paced_by_playback
    buf = AudioBuffer(TEST_PCM_FORMAT)
    buf.max_size_seconds = 2
    await buf._put(_make_chunk(0))
    await buf._put(_make_chunk(1))
    # read into a local, so mypy does not narrow the property for the asserts below
    paced_while_it_fits = buf.paced_by_playback
    assert not paced_while_it_fits

    putting = asyncio.ensure_future(buf._put(_make_chunk(2)))
    await asyncio.sleep(0)
    assert not putting.done()
    assert buf.paced_by_playback

    # reading on makes room, and the source still only goes on as fast as it is read
    assert await buf._get(chunk_number=1) == _make_chunk(1)
    await asyncio.wait_for(putting, 5)
    assert buf.seconds_available == 2
    assert buf.paced_by_playback
    await buf.clear()


@pytest.mark.asyncio
async def test_seekable_buffer_keeps_played_audio_for_a_skip_back() -> None:
    """A full window keeps the retained seconds behind playback and fills the rest ahead."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.BALANCED)
    max_size = buf.max_size_seconds
    assert buf._retain_seconds == PLAYED_AUDIO_RETENTION

    buf.fill(_make_source(max_size * 3), source_name="test")
    position = max_size
    async with asyncio.timeout(5):
        await buf._get(chunk_number=position)
        async with buf._data_available:
            await buf._data_available.wait_for(
                lambda: buf._discarded_chunks == position - PLAYED_AUDIO_RETENTION
            )
    await asyncio.sleep(0.05)

    assert buf.seconds_available == max_size
    assert buf.first_buffered_chunk == position - PLAYED_AUDIO_RETENTION
    assert buf.is_valid((position - PLAYED_AUDIO_RETENTION) * 1000)
    assert not buf.is_valid((position - PLAYED_AUDIO_RETENTION - 1) * 1000)
    # the rest of the window is audio ahead of playback
    ahead = buf.first_buffered_chunk + buf.seconds_available - position
    assert ahead == max_size - PLAYED_AUDIO_RETENTION
    await buf.clear()


@pytest.mark.asyncio
async def test_get_buffer_reuses_the_buffer_on_a_skip_back_within_retention() -> None:
    """A skip back into the retained audio is served without fetching the source again."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    source_seeks: list[int] = []

    def _get_media_stream(*_args: Any, seek_position: int, **_kwargs: Any) -> AsyncGenerator[bytes]:
        source_seeks.append(seek_position)
        return _make_source(1000)

    mass.streams.audio.get_media_stream = _get_media_stream
    details = _make_stream_details(MediaType.TRACK, duration=1000, allow_seek=True)
    buf = await AudioBuffer.get_buffer(mass, details, wait_ready=True)
    position = buf.max_size_seconds
    async with asyncio.timeout(5):
        await buf._get(chunk_number=position)
        async with buf._data_available:
            await buf._data_available.wait_for(
                lambda: buf._discarded_chunks == position - PLAYED_AUDIO_RETENTION
            )

    skip_back_ms = (position - 30) * 1000
    assert await AudioBuffer.get_buffer(mass, details, skip_back_ms) is buf
    assert source_seeks == [0]
    await asyncio.gather(*scheduled_tasks)
    await buf.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preset", "max_size"),
    [(preset, BUFFER_SIZE_MAP[preset]) for preset in BufferSize] + [(BufferSize.MINIMAL, 3)],
)
# None lags playback a full window behind the reader
@pytest.mark.parametrize("playback_lag", [0, 30, None])
async def test_seekable_retention_stays_within_the_window(
    preset: BufferSize, max_size: int, playback_lag: int | None
) -> None:
    """Retention leaves room ahead of playback and the window never grows past its size."""
    lag = max_size if playback_lag is None else playback_lag

    async def _tiny_source() -> AsyncGenerator[bytes]:
        for i in range(max_size * 3):
            yield bytes([i % 256])

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=preset)
    buf.max_size_seconds = max_size
    buf.playback_position = lambda b: max(0, b._read_position - lag)
    assert 0 <= buf._retain_seconds < max_size

    buf.fill(_tiny_source(), source_name="test")
    chunk_number = 0
    async with asyncio.timeout(10):
        async for chunk in buf.get_raw_stream():
            assert chunk == bytes([chunk_number % 256])
            assert buf.seconds_available <= max_size
            chunk_number += 1
    assert chunk_number == max_size * 3


@pytest.mark.asyncio
async def test_seekable_reader_beyond_a_full_window_is_not_blocked() -> None:
    """A reader asking for audio past a full window gets it once the producer makes room."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    max_size = buf.max_size_seconds
    buf.fill(_make_source(max_size + 20), source_name="test")
    async with asyncio.timeout(5):
        async with buf._data_available:
            await buf._data_available.wait_for(lambda: buf.seconds_available == max_size)
        assert await buf._get(chunk_number=max_size + 10) == _make_chunk(max_size + 10)
    assert buf.seconds_available <= max_size
    await buf.clear()


@pytest.mark.asyncio
async def test_seekable_retention_is_measured_from_playback() -> None:
    """Played audio is kept behind what the listener hears, not behind the reader."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.BALANCED)
    position = buf.max_size_seconds
    buf.playback_position = lambda _buf: float(position)
    buf.fill(_make_source(buf.max_size_seconds * 3), source_name="test")
    async with asyncio.timeout(5):
        await buf._get(chunk_number=position + 40)
        async with buf._data_available:
            await buf._data_available.wait_for(
                lambda: buf._discarded_chunks == position - PLAYED_AUDIO_RETENTION
            )
    await asyncio.sleep(0.05)

    assert buf.first_buffered_chunk == position - PLAYED_AUDIO_RETENTION
    assert buf.is_valid((position - PLAYED_AUDIO_RETENTION) * 1000)
    await buf.clear()


@pytest.mark.asyncio
async def test_seekable_reader_far_ahead_of_playback_is_not_blocked() -> None:
    """A reader running a full window ahead of playback still gets its audio."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    max_size = buf.max_size_seconds
    buf.playback_position = lambda _buf: 0.0
    buf.fill(_make_source(max_size + 20), source_name="test")
    async with asyncio.timeout(5):
        assert await buf._get(chunk_number=max_size + 10) == _make_chunk(max_size + 10)
    assert buf.seconds_available <= max_size
    await buf.clear()


@pytest.mark.asyncio
async def test_seekable_retention_without_playback_position_follows_the_reader() -> None:
    """An unknown playback position keeps the retained seconds behind the reader."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.BALANCED)
    position = buf.max_size_seconds
    buf.playback_position = lambda _buf: None
    buf.fill(_make_source(buf.max_size_seconds * 3), source_name="test")
    async with asyncio.timeout(5):
        await buf._get(chunk_number=position)
        async with buf._data_available:
            await buf._data_available.wait_for(
                lambda: buf._discarded_chunks == position - PLAYED_AUDIO_RETENTION
            )
    await asyncio.sleep(0.05)

    assert buf.first_buffered_chunk == position - PLAYED_AUDIO_RETENTION
    await buf.clear()


def _mass_with_queue(buffer: AudioBuffer | None, **queue_fields: Any) -> MagicMock:
    """Build a mass stub whose queue plays the given buffer."""
    fields: dict[str, Any] = {
        "active": True,
        "state": PlaybackState.PLAYING,
        "corrected_elapsed_time": 42.5,
        "current_item": SimpleNamespace(streamdetails=SimpleNamespace(buffer=buffer)),
    }
    fields.update(queue_fields)
    mass = MagicMock()
    mass.player_queues.get.return_value = SimpleNamespace(**fields)
    return mass


@pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.PAUSED])
def test_queue_playback_position_of_the_playing_buffer(state: PlaybackState) -> None:
    """The queue's elapsed time is reported for the buffer it is playing."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    mass = _mass_with_queue(buf, state=state)
    assert _queue_playback_position(mass, "queue_a", buf) == 42.5
    mass.player_queues.get.assert_called_once_with("queue_a")


@pytest.mark.parametrize(
    "queue_fields",
    [
        {"active": False},
        {"state": PlaybackState.IDLE},
        {"current_item": None},
        {"current_item": SimpleNamespace(streamdetails=None)},
    ],
)
def test_queue_playback_position_unknown_when_not_playing(queue_fields: dict[str, Any]) -> None:
    """No position is reported while the queue is not playing anything."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    assert _queue_playback_position(_mass_with_queue(buf, **queue_fields), "q", buf) is None


def test_queue_playback_position_unknown_for_another_items_buffer() -> None:
    """No position is reported for a buffer the queue is not playing."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    other = AudioBuffer(TEST_PCM_FORMAT)
    assert _queue_playback_position(_mass_with_queue(other), "q", buf) is None


def test_queue_playback_position_unknown_without_queue() -> None:
    """No position is reported when the queue no longer exists."""
    buf = AudioBuffer(TEST_PCM_FORMAT)
    mass = MagicMock()
    mass.player_queues.get.return_value = None
    assert _queue_playback_position(mass, "q", buf) is None


@pytest.mark.asyncio
async def test_new_buffer_follows_the_queue_playback_position() -> None:
    """A buffer created for a queue reports that queue's playback position."""
    details = _make_stream_details(
        MediaType.TRACK, duration=600, allow_seek=True, queue_id="queue_a"
    )
    queue = SimpleNamespace(
        active=True,
        state=PlaybackState.PLAYING,
        corrected_elapsed_time=12.0,
        crossfade_enabled=False,
        current_item=SimpleNamespace(streamdetails=details),
    )
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer(queue=queue)
    buffer, _seek = _new_buffer(mass, details, 0, "test")
    await asyncio.gather(*scheduled_tasks)

    assert buffer.playback_position is not None
    assert buffer.playback_position(buffer) == 12.0


@pytest.mark.asyncio
async def test_new_buffer_without_queue_has_no_playback_position() -> None:
    """A buffer not created for a queue has no playback position."""
    details = _make_stream_details(MediaType.TRACK, duration=600, allow_seek=True)
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    buffer, _seek = _new_buffer(mass, details, 0, "test")
    await asyncio.gather(*scheduled_tasks)

    assert buffer.playback_position is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_seekable_no_eviction_after_eof() -> None:
    """After EOF, reads from a full buffer do not evict chunks."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    max_size = buf.max_size_seconds

    buf.fill(_make_source(max_size), source_name="test")
    await asyncio.sleep(0.1)

    assert buf._eof_received
    assert buf.seconds_available == max_size

    # read should NOT evict since producer is done
    chunk = await buf._get(chunk_number=0)
    assert chunk == _make_chunk(0)
    assert buf._discarded_chunks == 0
    assert buf.seconds_available == max_size


# -- get_stream passthrough --


@pytest.mark.asyncio
async def test_get_stream_no_filters() -> None:
    """get_stream without filters passes through raw data."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.fill(_make_source(3), source_name="test")
    await asyncio.sleep(0.1)

    chunks = []
    async for chunk in buf.get_stream(output_format=TEST_PCM_FORMAT):
        chunks.append(chunk)

    assert len(chunks) == 3
    assert chunks[0] == _make_chunk(0)


# -- Rolling mode --


@pytest.mark.asyncio
async def test_rolling_mode_max_size() -> None:
    """ROLLING mode uses RADIO_BUFFER_SIZE."""
    buf = AudioBuffer(TEST_PCM_FORMAT, mode=BufferMode.ROLLING)
    assert buf.max_size_seconds == RADIO_BUFFER_SIZE


# -- Ready threshold with seek offset --


@pytest.mark.asyncio
async def test_ready_accounts_for_seek_offset() -> None:
    """Ready fires only after enough data past the seek point is buffered."""
    buf = AudioBuffer(TEST_PCM_FORMAT, ready_threshold=3)
    # simulate get_buffer setting the offset for a seek to 100s
    buf._discarded_chunks = 100
    buf._ready_at_chunk = 100 + 3  # seek_chunk + threshold

    await buf._put(ONE_SECOND_CHUNK)  # chunk 100
    assert not buf.ready.is_set()
    await buf._put(ONE_SECOND_CHUNK)  # chunk 101
    assert not buf.ready.is_set()
    await buf._put(ONE_SECOND_CHUNK)  # chunk 102
    assert buf.ready.is_set()


@pytest.mark.asyncio
async def test_chunk_numbering_with_seek_offset() -> None:
    """Chunks are numbered correctly when buffer starts at a seek offset."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    # simulate a buffer created for a seek to 300s
    buf._discarded_chunks = 300

    for i in range(5):
        await buf._put(_make_chunk(i))

    # chunk 300 should be the first chunk (value 0)
    result = await buf._get(chunk_number=300)
    assert result == _make_chunk(0)
    # chunk 304 should be the fifth chunk (value 4)
    result = await buf._get(chunk_number=304)
    assert result == _make_chunk(4)


@pytest.mark.asyncio
async def test_is_valid_with_seek_offset() -> None:
    """is_valid works correctly with a seek offset."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf._discarded_chunks = 300

    for _ in range(10):
        await buf._put(ONE_SECOND_CHUNK)

    # positions before the offset are invalid (discarded)
    assert not buf.is_valid(seek_position_ms=299_000)
    # positions within the buffer are valid
    assert buf.is_valid(seek_position_ms=300_000)
    assert buf.is_valid(seek_position_ms=305_000)


@pytest.mark.asyncio
async def test_raw_stream_with_seek_offset() -> None:
    """get_raw_stream works correctly when buffer has a seek offset."""
    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf._discarded_chunks = 300

    for i in range(5):
        await buf._put(_make_chunk(i))
    await buf._set_eof()

    chunks = []
    async for chunk in buf.get_raw_stream(seek_position_ms=300_000):
        chunks.append(chunk)

    assert len(chunks) == 5
    assert chunks[0] == _make_chunk(0)
    assert chunks[4] == _make_chunk(4)


# -- Callback error isolation --


@pytest.mark.asyncio
async def test_clear_fires_cancel_callbacks() -> None:
    """clear() fires registered cancel callbacks before removing them."""
    cancel_called = False

    def _cancel_callback() -> None:
        nonlocal cancel_called
        cancel_called = True

    buf = AudioBuffer(TEST_PCM_FORMAT, buffer_size=BufferSize.MINIMAL)
    buf.register_cancel_callback(_cancel_callback)
    await buf._put(ONE_SECOND_CHUNK)

    await buf.clear()
    assert cancel_called is True
    assert len(buf._cancel_callbacks) == 0


# -- Inactivity monitor --


@pytest.mark.asyncio
async def test_inactivity_monitor_releases_drained_buffer() -> None:
    """
    A buffer that has drained to empty is still released by the inactivity monitor.

    Regression test: the monitor previously only cleared when chunks remained, so an
    abandoned rolling buffer that drained to zero chunks looped forever and leaked it
    (and its producer/ffmpeg) until the process exited.
    """
    buf = AudioBuffer(TEST_PCM_FORMAT, mode=BufferMode.ROLLING)
    # no chunks buffered and last access long ago -> the buffer is inactive
    assert buf.seconds_available == 0
    buf._last_access_time = time.time() - 10_000

    await buf._monitor_inactivity(inactivity_timeout=0.01, check_interval=0.01)

    assert buf.cancelled is True


@pytest.mark.asyncio
async def test_inactivity_monitor_keeps_active_buffer() -> None:
    """A buffer that is still being accessed is not cleared by the inactivity monitor."""
    buf = AudioBuffer(TEST_PCM_FORMAT, mode=BufferMode.ROLLING)
    buf._last_access_time = time.time()

    monitor = asyncio.create_task(
        buf._monitor_inactivity(inactivity_timeout=5, check_interval=0.01)
    )
    await asyncio.sleep(0.05)

    assert not monitor.done()
    assert buf.cancelled is False

    monitor.cancel()
    with suppress(asyncio.CancelledError):
        await monitor


# -- Pre-buffering of the next queue item --


@pytest.fixture
async def mass_minimal(mass_minimal: MusicAssistant) -> MusicAssistant:
    """Extend the base fixture with the player_queues/streams stand-ins get_queue_item_stream needs."""
    mass_minimal.player_queues = SimpleNamespace(  # type: ignore[assignment]
        get_active_queue=lambda _queue_id: None,
        get_next_item=lambda _queue_id, _item_id: None,
        prepare_next_audio_buffer=lambda _queue_id, _item_id: None,
        track_fully_buffered=lambda _queue_id, _item_id: None,
        register_audio_buffer=lambda _queue_item, _audio_buffer: None,
        release_unneeded_audio=lambda _queue_id: None,
        wants_audio=lambda _queue_item: True,
        audio_in_scope=lambda _queue_item, _audio_buffer: True,
        queue_data_or_none=lambda _queue_id: None,
        has_stream_slot_to_take_over=lambda _provider_instance, _queue_id: False,
        refuse_held_stream_slot=lambda _provider_instance, _queue_id: None,
        report_source_failure=lambda _queue_item, _session_id: False,
    )
    mass_minimal.streams = MagicMock()
    return mass_minimal


class _FakeAudioBuffer:
    """AudioBuffer test double that streams a fixed run of 1-second chunks."""

    has_error = False
    pcm_format = TEST_PCM_FORMAT

    @classmethod
    async def get_buffer(cls, **_kwargs: Any) -> _FakeAudioBuffer:
        return cls()

    async def get_stream(self, **_kwargs: Any) -> AsyncGenerator[bytes]:
        async for chunk in _make_source(90):
            yield chunk


async def _stream_until_prebuffer_window(
    mass: MusicAssistant,
    *,
    next_item_media_type: MediaType,
    queue_id: str,
    is_realtime: bool = False,
    next_item_id: str = "next",
) -> list[str]:
    """
    Drive get_queue_item_stream for a 90s current TRACK item past the pre-buffer trigger point.

    Sets up a queue in which the streamed item is followed by an item of
    ``next_item_media_type`` and streams the current item to completion, so the pre-buffer
    trigger condition (evaluated once more than duration - 60 seconds of PCM has been
    yielded) gets a chance to fire. The queue's audible next item still points at the
    streamed item, as it does while the player's lead spans a track boundary.

    :param is_realtime: Whether the current item's source hands over its audio
        just-in-time.
    :param next_item_id: The id of the item that follows, "current" for the streamed item
        itself.
    :return: The item ids the successor was looked up for.
    """
    streamdetails = _make_stream_details(MediaType.TRACK, duration=90, allow_seek=True)
    streamdetails.is_realtime = is_realtime
    streamdetails.loudness = -10.0  # skip the audio-analysis hydration call
    current_item = QueueItem(
        queue_id=queue_id,
        queue_item_id="current",
        name="Current",
        duration=90,
        streamdetails=streamdetails,
    )
    next_item = SimpleNamespace(queue_item_id=next_item_id, media_type=next_item_media_type)
    queue = SimpleNamespace(next_item=current_item)
    mass.player_queues.get_active_queue = lambda _player_id: queue  # type: ignore[method-assign, assignment, return-value]
    looked_up: list[str] = []

    def _get_next_item(_queue_id: str, item_id: str) -> SimpleNamespace:
        looked_up.append(item_id)
        return next_item

    mass.player_queues.get_next_item = _get_next_item  # type: ignore[method-assign, assignment]

    controller = StreamsAudio(mass)
    with patch.object(audio_mod, "AudioBuffer", _FakeAudioBuffer):
        async for _chunk in controller.get_queue_item_stream(current_item, TEST_PCM_FORMAT):
            pass
    return looked_up


@pytest.mark.asyncio
async def test_sound_effect_next_item_triggers_prebuffer(mass_minimal: MusicAssistant) -> None:
    """A SOUND_EFFECT next item is pre-buffered like a track."""
    calls: list[tuple[str, str]] = []
    mass_minimal.player_queues.prepare_next_audio_buffer = (  # type: ignore[method-assign]
        lambda queue_id, queue_item_id, **_kwargs: calls.append((queue_id, queue_item_id))
    )

    await _stream_until_prebuffer_window(
        mass_minimal, next_item_media_type=MediaType.SOUND_EFFECT, queue_id="player_a"
    )

    assert calls == [("player_a", "current")]


@pytest.mark.asyncio
async def test_audio_source_next_item_is_not_prebuffered(mass_minimal: MusicAssistant) -> None:
    """A live AUDIO_SOURCE next item is still excluded from pre-buffering."""
    calls: list[tuple[str, str]] = []
    mass_minimal.player_queues.prepare_next_audio_buffer = (  # type: ignore[method-assign]
        lambda queue_id, queue_item_id, **_kwargs: calls.append((queue_id, queue_item_id))
    )

    await _stream_until_prebuffer_window(
        mass_minimal, next_item_media_type=MediaType.AUDIO_SOURCE, queue_id="player_a"
    )

    assert calls == []


@pytest.mark.asyncio
async def test_realtime_source_also_gets_the_fallback_prebuffer_trigger(
    mass_minimal: MusicAssistant,
) -> None:
    """
    A realtime track keeps the read-side trigger as its fallback.

    The fill-complete signal usually prepares the next item first, but a fill that
    completed before the player fetched the item left that to this trigger.
    """
    calls: list[tuple[str, str]] = []
    mass_minimal.player_queues.prepare_next_audio_buffer = (  # type: ignore[method-assign]
        lambda queue_id, queue_item_id, **_kwargs: calls.append((queue_id, queue_item_id))
    )

    await _stream_until_prebuffer_window(
        mass_minimal,
        next_item_media_type=MediaType.TRACK,
        queue_id="player_a",
        is_realtime=True,
    )

    assert calls == [("player_a", "current")]


@pytest.mark.asyncio
async def test_prebuffer_trigger_follows_the_streamed_item(mass_minimal: MusicAssistant) -> None:
    """The item after the streamed one is prepared while the audible next item lags behind."""
    calls: list[tuple[str, str]] = []
    mass_minimal.player_queues.prepare_next_audio_buffer = (  # type: ignore[method-assign]
        lambda queue_id, queue_item_id, **_kwargs: calls.append((queue_id, queue_item_id))
    )

    looked_up = await _stream_until_prebuffer_window(
        mass_minimal, next_item_media_type=MediaType.TRACK, queue_id="player_a"
    )

    assert looked_up == ["current"]
    assert calls == [("player_a", "current")]


@pytest.mark.asyncio
async def test_a_repeated_item_is_not_prepared_again_while_it_plays(
    mass_minimal: MusicAssistant,
) -> None:
    """With repeat one the item that follows is the streamed item, which is not prepared again."""
    calls: list[tuple[str, str]] = []
    mass_minimal.player_queues.prepare_next_audio_buffer = (  # type: ignore[method-assign]
        lambda queue_id, queue_item_id, **_kwargs: calls.append((queue_id, queue_item_id))
    )

    looked_up = await _stream_until_prebuffer_window(
        mass_minimal,
        next_item_media_type=MediaType.TRACK,
        queue_id="player_a",
        next_item_id="current",
    )

    assert set(looked_up) == {"current"}
    assert calls == []


@pytest.mark.asyncio
async def test_real_buffer_producer_error_reaches_queue_item_stream(
    mass_minimal: MusicAssistant,
) -> None:
    """A real AudioBuffer producer error is surfaced instead of a truncated stream."""

    async def _failing_source() -> AsyncGenerator[bytes]:
        yield ONE_SECOND_CHUNK
        raise RuntimeError("source failed")

    streamdetails = _make_stream_details(MediaType.SOUND_EFFECT, duration=90, allow_seek=True)
    streamdetails.loudness = -10.0
    queue_item = QueueItem(
        queue_id="player_a",
        queue_item_id="current",
        name="Current",
        duration=90,
        streamdetails=streamdetails,
    )
    cast("Any", mass_minimal.player_queues).get = MagicMock(return_value=None)
    cast("Any", mass_minimal.streams.audio).get_media_stream = MagicMock(
        return_value=_failing_source()
    )
    controller = StreamsAudio(mass_minimal)

    chunks: list[bytes] = []
    async for chunk in controller.get_queue_item_stream(
        queue_item, TEST_PCM_FORMAT, raise_on_error=False
    ):
        chunks.append(chunk)

    # the stream waits for the buffer to become playable, so a producer failure is
    # reported before any audio is served rather than truncating it mid-stream
    assert chunks == []
    assert streamdetails.stream_error is True
    assert queue_item.available


@pytest.mark.asyncio
async def test_stale_stream_error_reset_on_stream_start(mass_minimal: MusicAssistant) -> None:
    """A stream_error left on reused streamdetails is cleared when a new stream starts."""
    streamdetails = _make_stream_details(MediaType.TRACK, duration=90, allow_seek=True)
    streamdetails.loudness = -10.0  # skip the audio-analysis hydration call
    streamdetails.stream_error = True  # left over from a previously failed attempt
    queue_item = QueueItem(
        queue_id="player_a",
        queue_item_id="current",
        name="Current",
        duration=90,
        streamdetails=streamdetails,
    )
    controller = StreamsAudio(mass_minimal)

    with patch.object(audio_mod, "AudioBuffer", _FakeAudioBuffer):
        async for _chunk in controller.get_queue_item_stream(queue_item, TEST_PCM_FORMAT):
            pass

    assert streamdetails.stream_error is False


# -- Provider-filled buffers --


# -- Format probe --

PROBED_FLAC = FFMpegStreamInfo(codec=ContentType.FLAC, sample_rate=48000, bit_depth=24, channels=2)


def _make_unknown_format_details() -> StreamDetails:
    """Build stream details for a track whose provider did not declare its format."""
    details = _make_stream_details(MediaType.TRACK, duration=600, allow_seek=True)
    details.audio_format = AudioFormat(content_type=ContentType.UNKNOWN)
    return details


def _make_slot_limited_provider(
    acquire_stream_slot: Callable[..., Any],
) -> MagicMock:
    """Build a slot-limited music provider that hands out slots as given."""
    provider = MagicMock(spec=MusicProvider)
    provider.name = "Test"
    provider.instance_id = "test--1"
    provider.max_concurrent_streams = 1
    provider.acquire_stream_slot = acquire_stream_slot
    return provider


async def test_get_buffer_decodes_an_unknown_source_at_its_probed_format() -> None:
    """A source without a declared format is buffered at the format it turns out to have."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    requested_formats: list[AudioFormat] = []

    def _get_media_stream(
        _details: StreamDetails, pcm_format: AudioFormat, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        requested_formats.append(pcm_format)
        return _make_source(1)

    mass.streams.audio.get_media_stream = _get_media_stream
    details = _make_unknown_format_details()
    details.extra_input_args = ["-user_agent", "test"]
    details.verify_ssl = False

    with patch.object(
        audio_buffer_mod, "probe_audio_stream", AsyncMock(return_value=PROBED_FLAC)
    ) as probe:
        buffer = await AudioBuffer.get_buffer(mass, details, reason="test")
    try:
        probe.assert_awaited_once_with(
            details.path, ["-user_agent", "test"], pass_fds=(), verify_ssl=False
        )
        assert buffer.pcm_format.content_type == ContentType.PCM_S24LE
        assert (buffer.pcm_format.sample_rate, buffer.pcm_format.bit_depth) == (48000, 24)
        assert requested_formats == [buffer.pcm_format]
        assert details.audio_format.content_type == ContentType.FLAC
        assert details.audio_format.codec_type == ContentType.FLAC
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


def _declare_format(details: StreamDetails) -> None:
    details.audio_format = AudioFormat(content_type=ContentType.FLAC)


def _declare_codec(details: StreamDetails) -> None:
    details.audio_format = AudioFormat(
        content_type=ContentType.UNKNOWN, codec_type=ContentType.FLAC
    )


def _declare_decoded_format(details: StreamDetails) -> None:
    details.decoded_audio_format = AudioFormat(content_type=ContentType.PCM_S32LE, bit_depth=32)


def _make_radio(details: StreamDetails) -> None:
    details.media_type = MediaType.RADIO


def _make_realtime(details: StreamDetails) -> None:
    details.is_realtime = True


def _make_custom(details: StreamDetails) -> None:
    details.stream_type = StreamType.CUSTOM


def _make_multipart(details: StreamDetails) -> None:
    details.path = [MultiPartPath(path="http://example.com/part1.mp3")]


def _make_dff(details: StreamDetails) -> None:
    details.stream_type = StreamType.LOCAL_FILE
    details.path = "/music/track.dff"


@pytest.mark.parametrize(
    "adjust",
    [
        _declare_format,
        _declare_codec,
        _declare_decoded_format,
        _make_radio,
        _make_realtime,
        _make_custom,
        _make_multipart,
        _make_dff,
    ],
    ids=["known", "codec", "decoded", "radio", "realtime", "custom", "multipart", "dff"],
)
async def test_get_buffer_only_probes_an_unknown_on_demand_source(
    adjust: Callable[[StreamDetails], None],
) -> None:
    """Known formats and sources that can not be opened twice are not probed."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    details = _make_unknown_format_details()
    adjust(details)

    with patch.object(audio_buffer_mod, "probe_audio_stream", AsyncMock()) as probe:
        buffer = await AudioBuffer.get_buffer(mass, details, reason="test")
    try:
        probe.assert_not_awaited()
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


async def test_get_buffer_keeps_the_defaults_when_the_probe_fails() -> None:
    """A source that can not be probed is still played, at the default format."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    details = _make_unknown_format_details()

    with patch.object(audio_buffer_mod, "probe_audio_stream", AsyncMock(return_value=None)):
        buffer = await AudioBuffer.get_buffer(mass, details, reason="test")
    try:
        assert (buffer.pcm_format.sample_rate, buffer.pcm_format.bit_depth) == (44100, 16)
        assert details.audio_format == AudioFormat(content_type=ContentType.UNKNOWN)
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


async def test_get_buffer_probes_while_holding_a_source_stream_slot() -> None:
    """
    The probe opens the source, so it is charged a slot on the issuing provider.

    It takes that slot for the queue the stream details are for.
    """
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    slot_waits: list[float | None] = []
    slot_queues: list[str | None] = []
    slot_held = False

    @asynccontextmanager
    async def _acquire_stream_slot(
        wait_timeout: float | None, queue_id: str | None = None
    ) -> AsyncGenerator[None]:
        nonlocal slot_held
        slot_waits.append(wait_timeout)
        slot_queues.append(queue_id)
        slot_held = True
        try:
            yield
        finally:
            slot_held = False

    mass.get_provider.return_value = _make_slot_limited_provider(_acquire_stream_slot)
    held_during_probe: list[bool] = []

    async def _probe(*_args: Any, **_kwargs: Any) -> FFMpegStreamInfo:
        held_during_probe.append(slot_held)
        return PROBED_FLAC

    details = _make_unknown_format_details()
    details.queue_id = "queue_a"
    with patch.object(audio_buffer_mod, "probe_audio_stream", _probe):
        buffer = await AudioBuffer.get_buffer(mass, details, reason="test", source_wait_timeout=7.0)
    try:
        mass.get_provider.assert_called_with(details.provider, return_unavailable=True)
        assert held_during_probe == [True]
        assert slot_waits == [7.0]
        assert slot_queues == ["queue_a"]
        assert not slot_held
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


async def test_get_buffer_surfaces_a_saturated_provider_before_probing() -> None:
    """Without a free slot the typed capacity error surfaces, as it would from the producer."""
    mass, _start_analysis, _scheduled_tasks = _make_mass_for_get_buffer()
    provider = _make_slot_limited_provider(MagicMock())
    provider.acquire_stream_slot.return_value.__aenter__.side_effect = ProviderStreamLimitError(
        provider, 0
    )
    mass.get_provider.return_value = provider
    details = _make_unknown_format_details()

    with (
        patch.object(audio_buffer_mod, "probe_audio_stream", AsyncMock()) as probe,
        pytest.raises(ProviderStreamLimitError),
    ):
        await AudioBuffer.get_buffer(mass, details, reason="test", source_wait_timeout=0)

    provider.acquire_stream_slot.assert_called_once_with(0, queue_id=details.queue_id)
    probe.assert_not_awaited()
    assert details.buffer is None


async def test_get_buffer_probes_a_source_only_once() -> None:
    """A later buffer for the same source, e.g. after a seek, reuses the probed format."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    details = _make_unknown_format_details()

    with patch.object(
        audio_buffer_mod, "probe_audio_stream", AsyncMock(return_value=PROBED_FLAC)
    ) as probe:
        first = await AudioBuffer.get_buffer(mass, details, reason="test")
        await first.clear()
        details.buffer = None
        second = await AudioBuffer.get_buffer(mass, details, 120_000, reason="test")
    try:
        probe.assert_awaited_once()
        assert second.pcm_format == first.pcm_format
    finally:
        await asyncio.gather(*scheduled_tasks)
        await second.clear()


@pytest.mark.parametrize("resolves", [True, False], ids=["resolved", "unreachable"])
async def test_get_buffer_probes_the_hls_substream_the_producer_plays(resolves: bool) -> None:
    """An HLS source is probed on the substream it is decoded from, or not at all."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    mass.streams.audio.get_hls_substream = AsyncMock(
        return_value=SimpleNamespace(path="https://cdn.example.com/variant.m3u8")
        if resolves
        else None,
        side_effect=None if resolves else AudioError("playlist unavailable"),
    )
    details = _make_unknown_format_details()
    details.stream_type = StreamType.HLS
    details.path = "https://example.com/master.m3u8"

    with patch.object(
        audio_buffer_mod, "probe_audio_stream", AsyncMock(return_value=PROBED_FLAC)
    ) as probe:
        buffer = await AudioBuffer.get_buffer(mass, details, reason="test")
    try:
        mass.streams.audio.get_hls_substream.assert_awaited_once_with(
            "https://example.com/master.m3u8"
        )
        if resolves:
            probe.assert_awaited_once_with(
                "https://cdn.example.com/variant.m3u8", [], pass_fds=(), verify_ssl=True
            )
            assert buffer.pcm_format.sample_rate == 48000
        else:
            probe.assert_not_awaited()
            assert buffer.pcm_format.sample_rate == 44100
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()
