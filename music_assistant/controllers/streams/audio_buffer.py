"""
Audio buffer implementation for PCM audio streaming.

AudioBuffer is the primary interface for all buffered audio streaming in Music Assistant.
It stores raw decoded PCM audio (no filters applied) and provides methods to:
- Fill the buffer from any async generator of audio chunks
- Get raw or processed (filtered/resampled) audio streams
- Seek within buffered audio
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from contextlib import aclosing, contextmanager, nullcontext, suppress
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    StreamType,
)
from music_assistant_models.errors import AudioError

from music_assistant.constants import MASS_LOGGER_NAME, VERBOSE_LOG_LEVEL
from music_assistant.controllers.streams.constants import (
    BUFFER_INACTIVITY_TIMEOUT,
    BUFFER_SIZE_MAP,
    CONF_BUFFER_SIZE,
    CONF_BUFFER_SIZE_DEFAULT,
    DSD_BUFFER_MAX_BYTES,
    PLAYED_AUDIO_RETENTION,
    RADIO_BUFFER_SIZE,
    REALTIME_COLD_START_BANK,
    REALTIME_COLD_START_MAX_REMAINING,
    SEEK_WAIT_THRESHOLD,
    STREAM_SLOT_WAIT_TIMEOUT,
    BufferMode,
    BufferSize,
)
from music_assistant.helpers.audio import (
    arriving_audio_format,
    decoded_channels,
    decoded_pcm_format,
    is_dsd_stream,
)
from music_assistant.helpers.ffmpeg import (
    AUDIO_PROBE_TIMEOUT,
    apply_stream_info,
    get_ffmpeg_stream,
    get_lead_in_gain_filters,
    probe_audio_stream,
)
from music_assistant.helpers.provider_callers import check_provider_caller, refuse_provider
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    request_priority,
    set_request_priority,
)
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.item_gain import GainStage
    from music_assistant.helpers.dsp import ComplexFilter
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.audio_buffer")

# Callback signature for cancel observers: invoked when the buffer is cancelled/cleared.
CancelCallback = Callable[[], None]

# Media types whose audio is analysed from any start position: any ten minutes of them tell
# their loudness about as well as the whole. Other items are only analysed from their start.
ANALYZED_FROM_ANY_POSITION: Final = frozenset(
    {MediaType.RADIO, MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK}
)

# Maximum seconds to wait for the first playable audio, on top of any time the producer
# is allowed to spend waiting for a provider source-stream slot.
BUFFER_READY_TIMEOUT: Final[int] = 15


def max_buffer_seconds(
    buffer_size: BufferSize, pcm_format: AudioFormat, is_dsd: bool = False
) -> int:
    """
    Return how many seconds of an item may be kept in memory.

    :param buffer_size: The buffer size preset of the server.
    :param pcm_format: The PCM format the audio is kept in.
    :param is_dsd: Whether the audio is decoded from DSD.
    """
    seconds = BUFFER_SIZE_MAP[buffer_size]
    # Limit DSD retention without reducing decoded precision or sample rate. A buffer of
    # more than two channels takes a multiple of the bytes per second too and gets the
    # same bound.
    if is_dsd or pcm_format.channels > 2:
        seconds = min(
            seconds, max(1, DSD_BUFFER_MAX_BYTES[buffer_size] // pcm_format.pcm_sample_size)
        )
    return seconds


def read_position_ms(seek_position_ms: int, exact_seek: bool) -> int:
    """
    Return the position a buffer is read from for a stream that seeks into it.

    :param seek_position_ms: The position the stream asks for in milliseconds.
    :param exact_seek: Preserve millisecond precision instead of quantizing to 100 ms.
    """
    # align regular user seeks to 100ms steps to avoid rounding issues
    return seek_position_ms if exact_seek else (seek_position_ms // 100) * 100


class FilterLeadIn:
    """
    The audio ahead of a read of a buffer, for filters that have a memory.

    Filters that start on the audio that came before work on what follows as filters that
    never stopped. A read that gets a FilterLeadIn starts that much earlier and cuts what its
    filters make of it. Inside an item that is the audio ahead of its position in its
    buffer. At the start of an item it is the end of the read before it: a stream that plays
    its items back to back gives each of their reads the one FilterLeadIn it keeps.
    """

    def __init__(self, frames: Callable[[int], int]) -> None:
        """
        Initialize FilterLeadIn.

        :param frames: Returns how many frames ahead of a read its filters start on, given
            how many frames lie ahead of it: in its item, or that the filters of the read
            before it were given.
        """
        self.frames = frames
        self._end = b""
        self._end_layout: tuple[ContentType, int, int, int] | None = None
        self._end_gain = 0.0
        # of the read that asked for an end last
        self._asked_layout: tuple[ContentType, int, int, int] | None = None

    @property
    def holds_end(self) -> bool:
        """Return whether the end of a read is held for the read after it."""
        return bool(self._end)

    def clear(self) -> None:
        """Forget the end of the last read: what plays next does not follow it."""
        self._end, self._end_layout, self._end_gain = b"", None, 0.0

    def take_end(self, pcm_format: AudioFormat) -> tuple[bytes, float]:
        """
        Return the end of the last read, with the gain in dB it played at, and forget it.

        :param pcm_format: The PCM format of the read that starts on it. An end in another
            format is no start for it, so it gets none.
        """
        end, end_layout, gain = self._end, self._end_layout, self._end_gain
        self.clear()
        self._asked_layout = self._layout(pcm_format)
        return (end, gain) if end_layout == self._asked_layout else (b"", 0.0)

    def holds_start_of(self, read: FilterLeadIn) -> bool:
        """
        Return whether the end held here is the start a read asked its own lead-in for.

        :param read: The lead-in of a read that was started before this end was there.
        """
        return self.holds_end and self._end_layout == read._asked_layout

    async def keep_end(
        self,
        stream: AsyncGenerator[bytes],
        pcm_format: AudioFormat,
        gain: float = 0.0,
        start: bytes = b"",
        start_gain: float = 0.0,
    ) -> AsyncGenerator[bytes]:
        """
        Pass on the audio a read gives its filters and keep its end once it has given all.

        :param stream: The audio of the read, which is closed together with this stream.
        :param pcm_format: The PCM format of that audio.
        :param gain: The gain in dB the filters give that audio, which its end played at.
        :param start: Audio the filters get ahead of the stream.
        :param start_gain: The gain in dB the start played at.
        """
        # an end has one gain, so a start at another gain is no part of it
        kept_start = start if start_gain == gain else b""
        # the filters got the whole start, and the read after this one starts where they did
        size = len(start)
        last_two = (b"", kept_start)
        if start:
            yield start
        async with aclosing(stream):
            async for chunk in stream:
                size += len(chunk)
                last_two = (last_two[1], chunk)
                yield chunk
        frame_size = pcm_format.bit_depth // 8 * pcm_format.channels
        end = b"".join(last_two)
        # a read shorter than its lead-in leaves the audio it has
        if end_size := min(self.frames(size // frame_size) * frame_size, len(end)):
            self._end, self._end_layout = end[-end_size:], self._layout(pcm_format)
            self._end_gain = gain

    @staticmethod
    def _layout(pcm_format: AudioFormat) -> tuple[ContentType, int, int, int]:
        """Return what tells the PCM of one format from that of another."""
        return (
            pcm_format.content_type,
            pcm_format.sample_rate,
            pcm_format.bit_depth,
            pcm_format.channels,
        )


class AudioBufferEOF(Exception):
    """Exception raised when the audio buffer reaches end-of-file."""


class AudioBufferDiscarded(Exception):
    """
    Raised when a passive (analysis) reader requests a chunk evicted from the retained window.

    Means the reader fell behind the played audio the buffer keeps, so its session is dropped.
    """


class AudioNotWanted(Exception):
    """Raised when a buffer is asked for whose audio nothing wants any more."""


class BufferUser:
    """
    A party that waits for the audio of an AudioBuffer or reads it.

    A buffer keeps its audio for as long as a user reads it or waits to read it.
    """

    def __init__(self, name: str, reads: bool = True) -> None:
        """
        Initialize BufferUser.

        :param name: Who this is, for log lines.
        :param reads: Whether this party reads the audio or waits to read it. False for one
            that only waits for the audio to arrive, which keeps no buffer.
        """
        self.name = name
        self.reads = reads
        self._buffer: AudioBuffer | None = None

    def attach(self, buffer: AudioBuffer) -> None:
        """
        Start using the given buffer, in place of the one used until now.

        :param buffer: The buffer this party waits for or reads from here on.
        """
        if buffer is self._buffer:
            return
        previous, self._buffer = self._buffer, buffer
        buffer._add_user(self)
        if previous is not None:
            previous._drop_user(self)

    def release(self) -> None:
        """Stop using the buffer. Safe to call more than once."""
        previous, self._buffer = self._buffer, None
        if previous is not None:
            previous._drop_user(self)


def _refuse_reading_provider(_buffer: AudioBuffer, provider_domain: str) -> None:
    """
    Refuse a provider that reads the audio of a buffer.

    :param provider_domain: The domain of the provider.
    :raises ProviderPermissionDenied: Always.
    """
    refuse_provider(
        f"Provider {provider_domain} may not read the playback buffer: use mass.streams.visualizer "
        "to move along with the music, or an audio analysis provider to analyze it"
    )


class AudioBuffer:
    """
    Raw PCM audio buffer with seek support and optional filter processing.

    Stores audio in the original sample rate and bit depth.
    Use get_raw_stream() for unprocessed PCM and get_stream() for
    filtered/resampled output. The audio is for the server itself: a provider
    that reads it is refused with ProviderPermissionDenied.
    """

    def __init__(
        self,
        pcm_format: AudioFormat,
        buffer_size: BufferSize = BufferSize.BALANCED,
        mode: BufferMode = BufferMode.SEEKABLE,
        ready_threshold: int = 1,
        is_realtime: bool = False,
        is_live_stream: bool = False,
    ) -> None:
        """
        Initialize AudioBuffer.

        :param pcm_format: The PCM audio format specification.
        :param buffer_size: Buffer size preset.
        :param mode: Buffer mode (SEEKABLE for tracks, ROLLING for radio).
        :param ready_threshold: Seconds of audio to buffer before signaling ready.
        :param is_realtime: Whether the source hands its audio over at playback pace.
        :param is_live_stream: Whether the source is a live stream without a start, such as a
            radio station, which a reader joins where it is rather than at a position. A reader
            that comes after another one gets the last ready_threshold seconds of that one again.
        """
        self.pcm_format = pcm_format
        self.is_realtime = is_realtime
        self.is_live_stream = is_live_stream
        self.max_size_seconds = (
            RADIO_BUFFER_SIZE if mode == BufferMode.ROLLING else BUFFER_SIZE_MAP[buffer_size]
        )
        self.mode = mode
        self._ready_at_chunk = ready_threshold  # updated by get_buffer to account for seek
        self._chunks: deque[bytes] = deque()
        self._discarded_chunks = 0
        # what a live stream handed out last, as much as its start takes: a player that asks
        # twice at the start (a Sonos does) drops this, and starts from it on its second request
        self._last_handed_out: deque[bytes] = deque(maxlen=ready_threshold)
        # the chunk the last playback reader started at. On a live stream the position of the
        # player counts from there, as a player that asks again joins this buffer where it is
        self.reader_start = 0
        # furthest chunk a playback reader has requested
        self._read_position = 0
        self._lock = asyncio.Lock()
        self._data_available = asyncio.Condition(self._lock)
        self._space_available = asyncio.Condition(self._lock)
        self._eof_received = False
        self._producer_task: asyncio.Task[None] | None = None
        self._fill_started = time.monotonic()
        self._source_name = "unknown"
        self._last_access_time: float = time.time()
        self._inactivity_task: asyncio.Task[None] | None = None
        self._cancelled = False
        self._producer_error: Exception | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self.ready = asyncio.Event()
        # set once the source had to wait for room, so it goes on at the pace of its reader
        self.filled_up = asyncio.Event()
        self._cancel_callbacks: list[CancelCallback] = []
        self._ready_wait_lock = asyncio.Lock()
        # media second currently heard from this buffer (None if unknown),
        # so played audio is retained relative to what the listener hears
        self.playback_position: Callable[[AudioBuffer], float | None] | None = None
        self._users: list[BufferUser] = []
        self._release_task: asyncio.Task[None] | None = None
        # whether this buffer may give up its audio while nobody reads it; None means never
        self.may_release: Callable[[AudioBuffer], bool] | None = None
        # the queue this buffer was made for, if any
        self.queue_id: str | None = None
        # the channel count the stream this buffer plays in asks of it now; None for a
        # buffer of one or two channels, which every stream takes
        self.wanted_channels: Callable[[], int] | None = None
        # seconds of audio the whole item has, as an earlier stream measured or its source
        # reports, once the source has been opened and when that length can be trusted
        self.source_duration: float | None = None
        # whether that length is exact: one an earlier stream measured or the provider of the
        # stream reported, not one ffmpeg read from a header
        self.source_duration_exact = False
        # whether ffmpeg read a length from the source, be it one it estimated
        self.source_length_read = False

    # -- Properties --

    @property
    def cancelled(self) -> bool:
        """Return whether the buffer has been cancelled or cleared."""
        if self._cancelled:
            return True
        return self._producer_task is not None and self._producer_task.cancelled()

    @property
    def has_error(self) -> bool:
        """Return whether the producer encountered an error."""
        return self._producer_error is not None

    @property
    def seconds_available(self) -> int:
        """Return number of seconds of audio currently available."""
        return len(self._chunks)

    @property
    def duration_available(self) -> float:
        """Return the exact duration of resident PCM audio in seconds."""
        return sum(len(chunk) for chunk in self._chunks) / self.pcm_format.pcm_sample_size

    @property
    def is_buffering(self) -> bool:
        """Return whether the upstream source producer is still active."""
        return self._producer_task is not None and not self._producer_task.done()

    @property
    def paced_by_playback(self) -> bool:
        """
        Return whether the source only goes on as fast as its audio is played.

        That is a realtime source, or one whose buffer filled up. Its provider stream slot stays
        taken for about as long as its item plays.
        """
        return self.is_realtime or self.filled_up.is_set()

    @property
    def eof(self) -> bool:
        """
        Return whether the source stopped producing.

        A source that failed after delivering audio also ends here, so pair this with
        ``has_error`` when a clean finish is what matters.
        """
        return self._eof_received

    @property
    def is_playable(self) -> bool:
        """
        Return whether the buffer holds audio a consumer can play from where it starts.

        Its source delivered audio and was not cancelled and did not fail, so playing the
        item from there needs no new source (nor its stream slot).
        """
        return self.ready.is_set() and not self.cancelled and not self.has_error

    @property
    def first_buffered_chunk(self) -> int:
        """Return the chunk number of the oldest chunk still retained in the buffer."""
        return self._discarded_chunks

    @property
    def first_readable_chunk(self) -> int:
        """Return the chunk number of the oldest chunk `read_chunk_for_analysis` serves."""
        return self._discarded_chunks - len(self._last_handed_out)

    @property
    def source_name(self) -> str:
        """Return the name of the source that fills this buffer, for log lines."""
        return self._source_name

    @property
    def users(self) -> tuple[str, ...]:
        """Return the names of the parties that wait for this buffer's audio or read it."""
        return tuple(user.name for user in self._users)

    @property
    def has_readers(self) -> bool:
        """Return whether a party reads this buffer's audio, or is set to read it."""
        return any(user.reads for user in self._users)

    # -- Public methods --

    def release_if_unneeded(self) -> asyncio.Task[None] | None:
        """
        Give up the audio of this buffer, and its source, when nothing needs it.

        A buffer that is read, or that a party waits to read, is needed. Any other is kept
        or given up as ``may_release`` says. A buffer that gives its audio up is no longer
        valid from that moment, also while its source still takes its time to stop.

        :return: The task that releases the audio, or None when the buffer keeps it.
        """
        if self._release_task is not None and not self._release_task.done():
            return self._release_task
        producer = self._producer_task
        if self.cancelled or self.has_readers or (producer is not None and producer.cancelling()):
            # given up already, in use, or its source is being stopped
            return None
        if self.may_release is None or not self.may_release(self):
            return None
        LOGGER.debug("Releasing the audio of %s, which nothing needs", self._source_name)
        # no longer valid from here on: the source takes a moment to stop, and nobody may
        # take the buffer in the meantime
        self._cancelled = True
        # whoever waits for the first audio has nothing left to wait for
        self.ready.set()
        self._release_task = asyncio.get_running_loop().create_task(self.clear())
        return self._release_task

    def register_cancel_callback(self, callback: CancelCallback) -> None:
        """
        Register a callback to be invoked when the buffer is cancelled or cleared.

        :param callback: Callable with no arguments, invoked on cancel.
        """
        self._cancel_callbacks.append(callback)

    def is_valid(self, seek_position_ms: int = 0) -> bool:
        """
        Check if the buffer can serve the given seek position.

        A live stream serves any position, from where it is, while its source runs and
        nobody else reads it. A buffer that holds another channel count than the stream it
        plays in asks of it now serves nothing.

        :param seek_position_ms: The position to seek to in milliseconds.
        """
        if self.cancelled:
            return False
        if self.wanted_channels is not None and self.wanted_channels() != self.pcm_format.channels:
            return False

        # reset inactivity timer — checking validity is activity
        self._last_access_time = time.time()

        if self.is_live_stream:
            # a rolling buffer hands each chunk to one reader, so a second reader would
            # split the audio with the first
            return not self._eof_received and not self.has_readers

        seek_chunk = seek_position_ms // 1000

        if seek_chunk < self._discarded_chunks:
            return False

        total_chunks = self._discarded_chunks + len(self._chunks)
        if seek_chunk < total_chunks or self._eof_received:
            return True

        # The position is ahead of what the producer has made. One that runs
        # faster than playback covers that in a fraction of the time, so waiting
        # beats starting a new producer - but one that hands its audio over at
        # playback pace needs exactly as long as the gap, while a fresh producer
        # starts at the position right away (see get_buffer below).
        chunks_ahead = seek_chunk - total_chunks
        return chunks_ahead <= (0 if self.is_realtime else SEEK_WAIT_THRESHOLD)

    @check_provider_caller(_refuse_reading_provider)
    async def get_raw_stream(
        self,
        seek_position_ms: int = 0,
        exact_seek: bool = False,
        gain_stage: GainStage | None = None,
        lead_in_frames: int = 0,
        playing: asyncio.Event | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get raw (unprocessed) PCM audio from the buffer.

        :param seek_position_ms: Starting position in milliseconds.
        :param exact_seek: Preserve millisecond precision instead of quantizing to 100 ms.
        :param gain_stage: Applies a volume normalization gain; the audio then comes in the
            stage's output format.
        :param lead_in_frames: Start this many frames ahead of the position, with silence
            for the frames the buffer does not hold.
        :param playing: For a read ahead of playback: set once its audio plays. Until then
            the read goes no further than the buffer keeps the audio it starts at.
        """
        seek_position_ms = read_position_ms(seek_position_ms, exact_seek)
        chunk_number = seek_position_ms // 1000
        # handle fractional seek: trim leading samples from the first chunk
        fractional_ms = seek_position_ms % 1000
        trim_bytes = 0
        out_format = gain_stage.output_format if gain_stage else self.pcm_format
        bytes_per_sample = (out_format.bit_depth // 8) * out_format.channels
        if fractional_ms > 0:
            samples_to_trim = out_format.sample_rate * fractional_ms // 1000
            trim_bytes = samples_to_trim * bytes_per_sample
        lead_in_bytes = lead_in_frames * bytes_per_sample

        reader = BufferUser("reader")
        reader.attach(self)
        self._take_back_last_handed_out()
        # a rolling buffer hands out its oldest chunk, whatever was asked
        self.reader_start = (
            chunk_number if self.mode == BufferMode.SEEKABLE else self._discarded_chunks
        )
        read_ahead_end = chunk_number + self._retain_seconds
        try:
            while True:
                try:
                    if playing is not None and chunk_number >= read_ahead_end:
                        await playing.wait()
                    self._last_access_time = time.time()
                    chunk = await self._get(chunk_number=chunk_number)
                    if gain_stage is not None:
                        # a rolling buffer hands out its oldest chunk, whatever was asked
                        position = (
                            chunk_number
                            if self.mode == BufferMode.SEEKABLE
                            else self._discarded_chunks - 1
                        )
                        # the gain applies to the whole second, before a seek trims it
                        chunk = gain_stage.apply(position, chunk)
                    if lead_in_bytes > 0:
                        ahead = chunk[:trim_bytes]
                        if len(ahead) < lead_in_bytes:
                            ahead = self._second_ahead(chunk_number, gain_stage) + ahead
                        ahead = ahead[-lead_in_bytes:]
                        chunk = bytes(lead_in_bytes - len(ahead)) + ahead + chunk[trim_bytes:]
                        lead_in_bytes = trim_bytes = 0
                    if trim_bytes > 0:
                        chunk = chunk[trim_bytes:]
                        trim_bytes = 0
                    yield chunk
                    chunk_number += 1
                except AudioBufferEOF:
                    break
        finally:
            reader.release()

    @check_provider_caller(_refuse_reading_provider)
    async def read_chunk_for_analysis(self, chunk_number: int) -> bytes:
        """
        Return one PCM chunk for a passive (analysis) reader, waiting until it is available.

        A read-only accessor: it leaves the buffer untouched — no discard, no producer-space
        signalling, no inactivity-timer reset — so an analysis reader never affects playback's
        buffering. A live stream also serves the last seconds it handed out to playback, as it
        keeps no played audio beyond those.

        :param chunk_number: Absolute chunk index to read.
        :raises AudioBufferEOF: the stream ended before this chunk.
        :raises AudioBufferDiscarded: the chunk has been evicted from the retained window (the
            reader fell behind the played audio the buffer keeps) or the buffer was torn down.
        """
        async with self._data_available:
            while True:
                if self.cancelled:
                    raise AudioBufferDiscarded
                if chunk_number < self.first_readable_chunk:
                    raise AudioBufferDiscarded
                index = chunk_number - self._discarded_chunks
                if index < 0:
                    return self._last_handed_out[index]
                if index < len(self._chunks):
                    return self._chunks[index]
                if self._producer_error:
                    raise self._producer_error
                if self._eof_received:
                    raise AudioBufferEOF
                await self._data_available.wait()

    @check_provider_caller(_refuse_reading_provider)
    async def get_stream(
        self,
        output_format: AudioFormat,
        seek_position_ms: int = 0,
        filter_params: Sequence[str | ComplexFilter] | None = None,
        exact_seek: bool = False,
        gain_stage: GainStage | None = None,
        channel_conform: bool = True,
        lead_in: FilterLeadIn | None = None,
        start_on_lead_in: bool = True,
        filter_gain: float = 0.0,
        playing: asyncio.Event | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get processed audio from the buffer.

        Returns audio in the requested output format with optional filters applied.
        If no processing is needed, yields directly from the buffer.

        :param output_format: The desired output PCM format.
        :param seek_position_ms: Starting position in milliseconds.
        :param filter_params: FFmpeg filter parameters to apply.
        :param exact_seek: Preserve millisecond precision for the input buffer position.
        :param gain_stage: Applies a volume normalization gain ahead of the filters.
        :param channel_conform: Widen or fold the channel count before the filters.
            False when those filters already place the channels.
        :param lead_in: Starts the filters on the audio ahead of the read, which is no part
            of the audio returned, and takes the end of the read for the one after it.
        :param start_on_lead_in: False for a read that only leaves its end and starts its
            filters on nothing: its audio starts from silence, or its filters do not keep
            the number of frames.
        :param filter_gain: The gain in dB the filters give the audio of the read. The end
            of the read before it, which they start on, keeps the gain it played at.
        :param playing: For a read ahead of playback: set once its audio plays. Until then
            the read goes no further than the buffer keeps the audio it starts at.
        """
        input_format = gain_stage.output_format if gain_stage else self.pcm_format
        needs_ffmpeg = bool(filter_params) or input_format != output_format
        if not filter_params:
            # nothing that would cut it again
            lead_in = None
        own_frames, previous_end, previous_gain = 0, b"", 0.0
        if lead_in is not None:
            position = (
                read_position_ms(seek_position_ms, exact_seek) * input_format.sample_rate // 1000
            )
            if not start_on_lead_in:
                lead_in.clear()
            elif position and self.mode == BufferMode.SEEKABLE:
                # inside the item its own audio lies ahead
                lead_in.clear()
                own_frames = lead_in.frames(position)
            else:
                previous_end, previous_gain = lead_in.take_end(input_format)
        stream = self.get_raw_stream(
            seek_position_ms=seek_position_ms,
            exact_seek=exact_seek,
            gain_stage=gain_stage,
            lead_in_frames=own_frames,
            playing=playing,
        )
        if lead_in is not None:
            stream = lead_in.keep_end(
                stream, input_format, filter_gain, previous_end, previous_gain
            )
            frame_size = input_format.bit_depth // 8 * input_format.channels
            if lead_in_frames := own_frames + len(previous_end) // frame_size:
                filter_params = [*(filter_params or ()), f"atrim=start_sample={lead_in_frames}"]
            if previous_end and previous_gain != filter_gain:
                filter_params = [
                    *get_lead_in_gain_filters(
                        lead_in_frames, round(previous_gain - filter_gain, 2)
                    ),
                    *(filter_params or ()),
                ]
        if needs_ffmpeg:
            stream = get_ffmpeg_stream(
                audio_input=stream,
                input_format=input_format,
                output_format=output_format,
                filter_params=filter_params,
                channel_conform=channel_conform,
            )
        # closed together with this stream, so its reader leaves the buffer right away
        async with aclosing(stream):
            async for chunk in stream:
                yield chunk

    def fill(
        self,
        audio_source: AsyncGenerator[bytes],
        source_name: str = "unknown",
        on_complete: Callable[[], None] | None = None,
    ) -> None:
        """
        Start filling the buffer from an async generator of PCM audio chunks.

        :param audio_source: Async generator yielding 1-second PCM audio chunks.
        :param source_name: Name for logging purposes.
        :param on_complete: Called once the source delivered everything, after its
            generator (and the stream slot it held) has been released.
        """
        self._fill_started = time.monotonic()
        self._source_name = source_name

        async def _fill_task() -> None:
            # the producer reads the source for playback
            set_request_priority(RequestPriority.HIGH)
            chunk_count = 0
            status = "running"
            try:
                # aclosing guarantees the source generator (and any ffmpeg chain
                # behind it) is finalized immediately when this task is cancelled,
                # instead of lingering until garbage collection.
                async with aclosing(audio_source):
                    async for chunk in audio_source:
                        chunk_count += 1
                        await self._put(chunk)
                        await asyncio.sleep(0)
                if self._cancelled:
                    # given up before its source was opened, so it delivered nothing
                    status = "released"
                    return
                await self._set_eof()
                if on_complete is not None:
                    # isolated like the cancel callbacks in clear(): a failing
                    # callback must not retro-fail a source that delivered fully
                    try:
                        on_complete()
                    except Exception:
                        LOGGER.exception("Completion callback failed for %s", source_name)
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except Exception as err:
                status = "aborted with error"
                # record the error before the EOF signal below, so readers that
                # check for a producer error never observe the abort as a clean EOF
                self._producer_error = err
                raise
            finally:
                # signal EOF even on error if we produced valid chunks,
                # so the consumer can read all buffered data before seeing the error
                if status == "aborted with error" and chunk_count > 0:
                    await self._set_eof()
                LOGGER.log(
                    VERBOSE_LOG_LEVEL,
                    "fill: %s (%s chunks) for %s",
                    status,
                    chunk_count,
                    source_name,
                )

        loop = asyncio.get_running_loop()
        task = loop.create_task(_fill_task())
        self._attach_producer_task(task)

    async def clear(self, cancel_inactivity_task: bool = True) -> None:
        """Reset the buffer, clearing all data and cancelling active tasks."""
        chunk_count = len(self._chunks)
        LOGGER.log(
            VERBOSE_LOG_LEVEL,
            "AudioBuffer.clear: Resetting buffer (had %s chunks, producer: %s)",
            chunk_count,
            self._producer_task is not None,
        )
        if self._producer_task and not self._producer_task.done():
            self._producer_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._producer_task

        if cancel_inactivity_task and self._inactivity_task and not self._inactivity_task.done():
            self._inactivity_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._inactivity_task

        # signal cancel callbacks only if the stream did not complete normally
        if not self._eof_received:
            for callback in list(self._cancel_callbacks):
                try:
                    callback()
                except Exception:
                    LOGGER.exception("Cancel callback failed during clear")

        async with self._lock:
            self._chunks = deque()
            self._last_handed_out.clear()
            self._discarded_chunks = 0
            self._read_position = 0
            self._eof_received = False
            self._cancelled = True
            self._producer_error = None
            self.ready.clear()
            self._cancel_callbacks.clear()
            self._data_available.notify_all()
            self._space_available.notify_all()

    @staticmethod
    async def get_buffer(  # noqa: PLR0913
        mass: MusicAssistant,
        streamdetails: StreamDetails,
        seek_position_ms: int = 0,
        wait_ready: bool = False,
        reason: str = "",
        source_wait_timeout: float | None = STREAM_SLOT_WAIT_TIMEOUT,
        on_complete: Callable[[], None] | None = None,
        user: BufferUser | None = None,
        may_release: Callable[[AudioBuffer], bool] | None = None,
        on_created: Callable[[AudioBuffer], None] | None = None,
        wanted: Callable[[], bool] | None = None,
        stream_channels: Callable[[], int] | None = None,
    ) -> AudioBuffer:
        """
        Get or create an AudioBuffer for the given streamdetails.

        Reuses an existing valid buffer if available.
        Buffer size is determined from the streams controller configuration.

        :param mass: The MusicAssistant instance.
        :param streamdetails: The stream details for the media.
        :param seek_position_ms: Position in milliseconds to start from.
        :param wait_ready: If True, wait for the first chunk before returning.
        :param reason: Caller context for logging (e.g. 'prepare', 'streaming').
        :param source_wait_timeout: Maximum seconds the producer may wait for a free
            source-stream slot on the providing music provider, or None to wait
            without a timeout.
        :param on_complete: Called once the source of a newly created buffer has delivered
            all of its audio. Not called when an existing buffer is reused.
        :param user: The party the buffer is for, which uses it from here until it calls
            ``release``. Without one this call only waits for the buffer, which keeps nothing.
        :param may_release: Tells whether a newly created buffer may give up its audio
            while nobody reads it. Not applied when an existing buffer is reused.
        :param on_created: Called with a newly created buffer before its source starts to
            fill it. Not called when an existing buffer is reused.
        :param wanted: Tells whether the audio is still wanted, asked before a new buffer is
            made and before its source is probed. Not asked when an existing buffer is reused.
        :param stream_channels: Tells the channel count of the stream the audio plays in
            (see `StreamsAudio.stream_channel_count`), which sets how many channels a newly
            created buffer holds and whether it can be reused later. Stereo without it.
        :raises AudioNotWanted: If the audio is no longer wanted before a buffer is made, or
            the buffer gave its audio up while this call waited for it.
        :raises AudioError: If the buffer does not become ready: the producer's own AudioError
            (such as ProviderStreamLimitError) as it is, any other failure wrapped in one.
        :raises ProviderStreamLimitError: If a source in an unknown format can not get a
            source-stream slot to detect that format within the timeout.
        """
        log_prefix = f"get_buffer[{reason}]" if reason else "get_buffer"
        # the producer may spend its source wait before the first byte arrives,
        # so the readiness budget covers that wait on top of the audio itself
        ready_timeout = BUFFER_READY_TIMEOUT + (source_wait_timeout or 0)

        # reuse existing valid buffer
        existing_buffer: AudioBuffer | None = streamdetails.buffer
        if existing_buffer is not None:
            if existing_buffer.has_error or not existing_buffer.is_valid(seek_position_ms):
                LOGGER.debug(
                    "%s: Existing buffer invalid for %s (seek_ms: %s, discarded: %s)",
                    log_prefix,
                    streamdetails.uri,
                    seek_position_ms,
                    existing_buffer._discarded_chunks,
                )
                streamdetails.buffer = None
                # a still-filling producer holds one of the provider's source-stream slots.
                # The replacement needs a slot, so take this one back only when the provider
                # has none free - otherwise a superseded consumer keeps draining its audio.
                provider = mass.get_provider(streamdetails.provider, return_unavailable=True)
                must_release_slot = (
                    existing_buffer.is_buffering
                    and isinstance(provider, MusicProvider)
                    and provider.max_concurrent_streams is not None
                    and not provider.has_available_stream_slot
                )
                if must_release_slot:
                    await asyncio.shield(existing_buffer.clear())
                else:
                    # nothing reads it through the stream details any more; a consumer
                    # that still reads it via its local reference keeps it until it leaves
                    existing_buffer.release_if_unneeded()
            else:
                LOGGER.debug(
                    "%s: Reusing buffer for %s - available: %ss, seek_ms: %s, discarded: %s",
                    log_prefix,
                    streamdetails.uri,
                    existing_buffer.seconds_available,
                    seek_position_ms,
                    existing_buffer._discarded_chunks,
                )
                with existing_buffer._used_by(user, reason):
                    if wait_ready:
                        await existing_buffer._wait_until_ready(
                            streamdetails, ready_timeout, log_prefix
                        )
                return existing_buffer

        if _needs_format_probe(streamdetails):
            await _probe_source_format(mass, streamdetails, source_wait_timeout, wanted)
        # asked after every wait above, and nothing waits between here and the start of
        # the source below
        if wanted is not None and not wanted():
            raise AudioNotWanted(streamdetails.uri)
        audio_buffer, buffer_seek_seconds = _new_buffer(
            mass,
            streamdetails,
            seek_position_ms,
            log_prefix,
            session_start=reason == "prepare",
            stream_channels=stream_channels,
        )
        if on_created is not None:
            on_created(audio_buffer)

        # start filling from the media stream (seek in seconds for FFmpeg)
        audio_source = mass.streams.audio.get_media_stream(
            streamdetails,
            audio_buffer.pcm_format,
            seek_position=buffer_seek_seconds,
            filter_params=None,
            source_wait_timeout=source_wait_timeout,
            slot_holder=audio_buffer,
        )

        audio_buffer.may_release = may_release
        with audio_buffer._used_by(user, reason):
            audio_buffer.fill(audio_source, source_name=streamdetails.uri, on_complete=on_complete)
            if wait_ready:
                await audio_buffer._wait_until_ready(streamdetails, ready_timeout, log_prefix)

        return audio_buffer

    # -- Private methods --

    def _add_user(self, user: BufferUser) -> None:
        """Add a party that waits for this buffer's audio or reads it."""
        self._users.append(user)

    def _drop_user(self, user: BufferUser) -> None:
        """Remove a user, which gives the audio up when nothing needs it any more."""
        self._users.remove(user)
        self.release_if_unneeded()

    @contextmanager
    def _used_by(self, user: BufferUser | None, reason: str) -> Iterator[None]:
        """
        List who the buffer is for, for the duration of the context or beyond.

        :param user: The party the buffer is for, which goes on using it afterwards.
            Without one, a stand-in that only waits is listed until the context ends.
        :param reason: Caller context, which names that stand-in.
        """
        if user is not None:
            user.attach(self)
            yield
            return
        waiter = BufferUser(reason or "waiting", reads=False)
        waiter.attach(self)
        try:
            yield
        finally:
            waiter.release()

    async def _wait_until_ready(
        self, streamdetails: StreamDetails, ready_timeout: float, log_prefix: str
    ) -> None:
        """
        Wait until this buffer can serve playback or raise its producer failure.

        :param streamdetails: Stream details currently referencing this buffer.
        :param ready_timeout: Maximum seconds to wait for enough buffered audio.
        :param log_prefix: Caller context for logging.
        :raises AudioNotWanted: If the buffer gave its audio up because nothing needed it.
        """
        async with self._ready_wait_lock:
            if not self.ready.is_set():
                try:
                    await asyncio.wait_for(self.ready.wait(), timeout=ready_timeout)
                except TimeoutError as err:
                    # clear() does not wake this wait, and only marks the buffer cancelled
                    # once the producer is gone - so a buffer released elsewhere (to free a
                    # stream slot) lands here on an abort of our own making
                    producer = self._producer_task
                    releasing = self.cancelled or bool(producer and producer.cancelling())
                    if not releasing:
                        LOGGER.warning(
                            "%s: Gave up on %s (%s) after %.2fs, %ss buffered",
                            log_prefix,
                            streamdetails.provider,
                            streamdetails.uri,
                            time.monotonic() - self._fill_started,
                            self.seconds_available,
                        )
                    producer_error = await self._clear_failed_buffer(streamdetails)
                    if isinstance(producer_error, AudioError):
                        raise producer_error from err
                    raise AudioError("Timeout waiting for audio data") from (producer_error or err)
            if self._release_task is not None:
                # given up while this call waited for it
                raise AudioNotWanted(streamdetails.uri)
            # ready was signaled but check if it was due to a producer error
            # (ready is also set by _notify_on_producer_error)
            if not self.has_error:
                return
            producer_error = await self._clear_failed_buffer(streamdetails)
            # surface a typed producer failure (e.g. a source capacity limit) as-is,
            # so callers can act on it instead of on a generic wrapper
            if isinstance(producer_error, AudioError):
                raise producer_error
            raise AudioError("Failed to stream audio") from producer_error

    async def _clear_failed_buffer(self, streamdetails: StreamDetails) -> Exception | None:
        """
        Detach and clear this buffer after preparation failed.

        :param streamdetails: Stream details currently referencing this buffer.
        :return: The producer error recorded before the buffer was cleared.
        """
        producer_error = self._producer_error
        if streamdetails.buffer is self:
            streamdetails.buffer = None
        await asyncio.shield(self.clear())
        return producer_error

    async def _put(self, chunk: bytes) -> None:
        """
        Put a 1-second chunk of PCM audio into the buffer.

        Waits for space when the buffer is full (backpressure).
        """
        async with self._lock:
            if self._cancelled:
                return

            if self._eof_received:
                LOGGER.log(
                    VERBOSE_LOG_LEVEL, "AudioBuffer._put: EOF already received, rejecting chunk"
                )
                return

            # wait for room when the buffer is full
            await self._wait_for_space()

            chunk_position = self._discarded_chunks + len(self._chunks)
            self._chunks.append(chunk)
            if LOGGER.isEnabledFor(VERBOSE_LOG_LEVEL):
                LOGGER.log(
                    VERBOSE_LOG_LEVEL,
                    "AudioBuffer._put: Added chunk at position %s (size: %s bytes, buffer: %s)",
                    chunk_position,
                    len(chunk),
                    len(self._chunks),
                )

            if not self.ready.is_set() and (
                self._discarded_chunks + len(self._chunks) >= self._ready_at_chunk
                or len(self._chunks) >= self.max_size_seconds
            ):
                self._mark_ready()

            self._data_available.notify_all()

    async def _set_eof(self) -> None:
        """Signal that no more data will be added to the buffer."""
        async with self._lock:
            LOGGER.log(
                VERBOSE_LOG_LEVEL,
                "AudioBuffer._set_eof: Marking EOF (buffer has %s chunks)",
                len(self._chunks),
            )
            self._eof_received = True
            if not self.ready.is_set():
                self._mark_ready()
            self._data_available.notify_all()
            self._space_available.notify_all()

    def _mark_ready(self) -> None:
        """Signal that the buffer holds audio a consumer can start playing."""
        self.ready.set()
        # a source that failed or ended empty also lands here, without the
        # buffer ever having become playable
        if self._chunks and not self.has_error:
            LOGGER.debug(
                "AudioBuffer: %s became ready after %.2fs",
                self._source_name,
                time.monotonic() - self._fill_started,
            )

    async def _get(self, chunk_number: int = 0) -> bytes:
        """
        Get one second of audio at the given chunk position.

        Waits until the chunk is available.

        :raises AudioBufferEOF: If EOF is reached or the buffer was cleared.
        :raises AudioError: If the chunk has been discarded or the producer failed.
        """
        async with self._data_available:
            if len(self._chunks) == 0:
                # Producer errors also set EOF after buffered data; preserve the real failure.
                if self._producer_error:
                    raise self._producer_error
                if self._eof_received or self.cancelled:
                    raise AudioBufferEOF
            if self.cancelled:
                raise AudioBufferEOF

            if self.mode == BufferMode.ROLLING:
                return await self._get_rolling()

            return await self._get_seekable(chunk_number)

    async def _get_rolling(self) -> bytes:
        """
        Pop the next chunk from the buffer (FIFO).

        Must be called while holding _data_available lock.
        """
        while len(self._chunks) == 0:
            if self._producer_error:
                raise self._producer_error
            if self.cancelled or self._eof_received:
                raise AudioBufferEOF
            await self._data_available.wait()

        result = self._chunks.popleft()
        self._discarded_chunks += 1
        if self.is_live_stream:
            self._last_handed_out.append(result)
        self._space_available.notify_all()
        return result

    def _second_ahead(self, chunk_number: int, gain_stage: GainStage | None) -> bytes:
        """
        Return the second of audio ahead of a chunk, or nothing when the buffer does not hold it.

        :param chunk_number: The chunk the second lies ahead of.
        :param gain_stage: Applies a volume normalization gain.
        """
        index = chunk_number - 1 - self._discarded_chunks
        if self.mode != BufferMode.SEEKABLE or not 0 <= index < len(self._chunks):
            return b""
        chunk = self._chunks[index]
        return gain_stage.apply(chunk_number - 1, chunk) if gain_stage else chunk

    def _take_back_last_handed_out(self) -> None:
        """Put the audio a live stream handed out last in front again, for a new reader."""
        self._chunks.extendleft(reversed(self._last_handed_out))
        self._discarded_chunks -= len(self._last_handed_out)
        self._last_handed_out.clear()

    async def _get_seekable(self, chunk_number: int) -> bytes:
        """
        Get a specific chunk by number from the buffer.

        Must be called while holding _data_available lock.
        """
        if chunk_number < self._discarded_chunks:
            msg = (
                f"Chunk {chunk_number} has been discarded "
                f"(buffer starts at {self._discarded_chunks})"
            )
            raise AudioError(msg)

        if chunk_number > self._read_position:
            # lets a producer blocked on a full window evict audio played long enough ago
            self._read_position = chunk_number
            self._space_available.notify_all()

        buffer_index = chunk_number - self._discarded_chunks
        while buffer_index >= len(self._chunks):
            # Producer errors also set EOF after buffered data; preserve the real failure.
            if self._producer_error:
                raise self._producer_error
            if self.cancelled or self._eof_received:
                raise AudioBufferEOF
            await self._data_available.wait()
            buffer_index = chunk_number - self._discarded_chunks

        # another reader of this buffer can move playback on far enough to evict the chunk
        # this one was waiting for
        if buffer_index < 0:
            msg = (
                f"Chunk {chunk_number} has been discarded "
                f"(buffer starts at {self._discarded_chunks})"
            )
            raise AudioError(msg)
        return self._chunks[buffer_index]

    @property
    def _retain_seconds(self) -> int:
        """Return how many seconds of played audio a full window keeps for a skip back."""
        # a fraction of the window, so most of it stays available for audio ahead
        return min(PLAYED_AUDIO_RETENTION, self.max_size_seconds // 5)

    async def _wait_for_space(self) -> None:
        """
        Wait until buffer has space. Must be called while holding _lock.

        A seekable buffer makes room by evicting audio played more than the retained
        seconds ago, and otherwise waits for playback to move on.
        """
        while len(self._chunks) >= self.max_size_seconds:
            if self._cancelled:
                return
            if self.mode == BufferMode.SEEKABLE and self._discarded_chunks < self._evict_floor():
                self._chunks.popleft()
                self._discarded_chunks += 1
                continue
            self.filled_up.set()
            await self._space_available.wait()

    def _evict_floor(self) -> int:
        """Return the oldest chunk a full seekable window must keep."""
        read = self._read_position
        keep_from = read
        if self.playback_position and (position := self.playback_position(self)) is not None:
            keep_from = min(read, int(position))
        min_ahead = max(self._retain_seconds, self.max_size_seconds - 2 * self._retain_seconds, 1)
        # the second term keeps room ahead of the reader however far it runs ahead of
        # playback, so a reader waiting on the producer is never deadlocked
        return max(keep_from - self._retain_seconds, read - self.max_size_seconds + min_ahead)

    def _attach_producer_task(self, task: asyncio.Task[Any]) -> None:
        """Attach a background task that fills the buffer."""
        self._producer_task = task

        def _on_producer_done(t: asyncio.Task[Any]) -> None:
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None and isinstance(exc, Exception):
                self._producer_error = exc
                loop = asyncio.get_running_loop()
                task = loop.create_task(self._notify_on_producer_error())
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

        task.add_done_callback(_on_producer_done)

        if self._inactivity_task is None or self._inactivity_task.done():
            self._last_access_time = time.time()
            loop = asyncio.get_running_loop()
            self._inactivity_task = loop.create_task(self._monitor_inactivity())

    async def _monitor_inactivity(
        self, inactivity_timeout: float = BUFFER_INACTIVITY_TIMEOUT, check_interval: float = 30
    ) -> None:
        """
        Clear the buffer once it has been inactive for inactivity_timeout seconds.

        :param inactivity_timeout: Seconds without access before the buffer is released.
        :param check_interval: Seconds between inactivity checks.
        """
        while True:
            await asyncio.sleep(check_interval)
            time_since_access = time.time() - self._last_access_time
            # break on inactivity regardless of how many chunks remain: a rolling buffer
            # that has drained to empty (e.g. an abandoned radio stream) must still release
            # its resources and stop this monitor, otherwise the task loops forever
            if time_since_access > inactivity_timeout:
                LOGGER.log(
                    VERBOSE_LOG_LEVEL,
                    "AudioBuffer: No activity for %.1fs, clearing (%s chunks)",
                    time_since_access,
                    len(self._chunks),
                )
                break
        await self.clear(cancel_inactivity_task=False)

    async def _notify_on_producer_error(self) -> None:
        """Notify waiting consumers that the producer has failed."""
        async with self._lock:
            if not self.ready.is_set():
                self.ready.set()
            self._data_available.notify_all()


def _new_buffer(
    mass: MusicAssistant,
    streamdetails: StreamDetails,
    seek_position_ms: int,
    log_prefix: str,
    *,
    session_start: bool = False,
    stream_channels: Callable[[], int] | None = None,
) -> tuple[AudioBuffer, int]:
    """
    Create the buffer for the given stream details and attach it to them.

    :param mass: The MusicAssistant instance.
    :param streamdetails: The stream details the buffer belongs to.
    :param seek_position_ms: Position in milliseconds playback starts from.
    :param log_prefix: Caller context for logging.
    :param session_start: Whether this buffer starts a playback session rather than
        preparing the next item of one.
    :param stream_channels: Tells the channel count of the stream the audio plays in, stereo
        without it.
    :return: The buffer and the position (in seconds) its producer should start at.
    """
    # determine buffer size from config
    buffer_size = BufferSize(
        mass.config.get_raw_core_config_value("streams", CONF_BUFFER_SIZE, CONF_BUFFER_SIZE_DEFAULT)
    )
    mode = (
        BufferMode.ROLLING
        if (not streamdetails.duration or not streamdetails.allow_seek)
        else BufferMode.SEEKABLE
    )

    # convert ms to seconds for get_media_stream (FFmpeg works in seconds)
    seek_seconds = seek_position_ms // 1000

    # for large seeks without existing buffer, start at seek position.
    # A realtime source can not produce the skipped audio any faster than playback,
    # so it always seeks at the source instead of buffering up to the seek point.
    buffer_seek_seconds = seek_seconds if streamdetails.is_realtime or seek_seconds > 60 else 0

    # the stream details take the channel count ffmpeg reads once the source is open, so
    # what the buffer is sized on is kept. One and two channels are buffered as they are,
    # whatever the stream they play in
    source_channels = arriving_audio_format(streamdetails).channels
    follows_stream = stream_channels if source_channels > 2 else None
    pcm_format = _buffer_pcm_format(streamdetails, follows_stream() if follows_stream else 2)

    # determine ready threshold: how many seconds of audio must be buffered
    # before signaling ready for playback
    queue = mass.player_queues.get(streamdetails.queue_id) if streamdetails.queue_id else None
    crossfade_enabled = bool(
        queue and queue.crossfade_enabled and streamdetails.media_type == MediaType.TRACK
    )
    if streamdetails.is_realtime:
        # A realtime source fills the buffer at playback pace, so every second of
        # audio asked for here is a second of extra startup delay - on a seek or a
        # track change as much as on a start. The queue's crossfade setting buys
        # nothing for such a source, because its fade streams in as it arrives and
        # is sized by the tail the outgoing track banked, not by what is resident
        # here.
        # A radio station gets one second more: one that sends no burst at its start
        # fills one chunk per second, and a player that starts on a single chunk (a
        # Sonos does on 24-bit FLAC) runs dry each time before the next one is in.
        ready_threshold = 2 if streamdetails.media_type == MediaType.RADIO else 1
        remaining = (streamdetails.duration or 0) - seek_seconds
        if (
            session_start
            and 0 < remaining < REALTIME_COLD_START_MAX_REMAINING
            and _has_single_source_slot(mass, streamdetails)
        ):
            # the first boundary comes before the player could build up a lead of its
            # own, so hand it one. A preload at a boundary never banks: with the
            # source's slot only freed by the item that just ended, it would just take
            # more of the tail from the fade, or widen the gap the player has to bridge
            # where there is no fade.
            ready_threshold = max(ready_threshold, REALTIME_COLD_START_BANK)
    elif crossfade_enabled:
        ready_threshold = 8
    else:
        ready_threshold = 2

    max_size = max_buffer_seconds(buffer_size, pcm_format, is_dsd_stream(streamdetails))
    if mode == BufferMode.ROLLING:
        max_size = min(max_size, RADIO_BUFFER_SIZE)
    # cap threshold at buffer capacity to prevent deadlock
    ready_threshold = min(ready_threshold, max_size)
    if seek_seconds - buffer_seek_seconds + ready_threshold > max_size:
        buffer_seek_seconds = seek_seconds

    LOGGER.debug(
        "%s: Creating new buffer for %s (mode: %s, size: %s, seek_ms: %s)",
        log_prefix,
        streamdetails.uri,
        mode,
        buffer_size,
        seek_position_ms,
    )
    audio_buffer = AudioBuffer(
        pcm_format,
        buffer_size,
        mode,
        ready_threshold=ready_threshold,
        is_realtime=streamdetails.is_realtime,
        is_live_stream=streamdetails.media_type == MediaType.RADIO and not streamdetails.duration,
    )
    audio_buffer.max_size_seconds = max_size
    # align chunk numbering with the actual stream start position so that
    # get_raw_stream(seek_position_ms) requests the correct chunk number
    audio_buffer._discarded_chunks = buffer_seek_seconds
    # set the chunk number at which the buffer should signal ready,
    # accounting for seek position so we have enough data past the seek point
    seek_chunk = seek_position_ms // 1000
    audio_buffer._ready_at_chunk = seek_chunk + ready_threshold
    streamdetails.buffer = audio_buffer
    if follows_stream is not None:
        audio_buffer.wanted_channels = lambda: decoded_channels(source_channels, follows_stream())
    if streamdetails.queue_id:
        audio_buffer.playback_position = partial(
            _queue_playback_position, mass, streamdetails.queue_id
        )

    # attach analyze jobs for ahead-of-time processing
    # skip AudioSource and SoundEffect — they should not feed the long-running analyzer flow
    # (radio still runs analysis; the analyzer caps it at 10 minutes)
    # the analysis reads the stereo mix of a buffer of more than two channels, which is that
    # of the item only when the buffer holds the channels of its source as they are
    if (
        streamdetails.media_type not in (MediaType.AUDIO_SOURCE, MediaType.SOUND_EFFECT)
        and (seek_position_ms == 0 or streamdetails.media_type in ANALYZED_FROM_ANY_POSITION)
        and (pcm_format.channels <= 2 or pcm_format.channels == source_channels)
    ):
        # audio analysis providers (loudness, beat tracking, key detection, etc.).
        # Fire-and-forget: analysis setup — including a possible model (re)load — must never
        # delay the buffer fill. The analysis worker reads the retained chunks once ready.
        # It is background work, whatever priority the stream that feeds it runs at.
        with request_priority(RequestPriority.LOW):
            mass.create_task(
                mass.streams.audio_analysis.start_analysis(audio_buffer, streamdetails)
            )

    return audio_buffer, buffer_seek_seconds


def _buffer_pcm_format(streamdetails: StreamDetails, stream_channels: int = 2) -> AudioFormat:
    """
    Return the PCM format a buffer for these streamdetails holds.

    The buffer stores decoded PCM, so it follows the audio that actually
    arrives: ``audio_format`` may describe a source the provider decoded on our
    behalf and can differ in depth or rate, in which case deriving the buffer
    from it would resample or truncate real audio. It holds the channels of the
    source, in no more of them than the stream it plays in has.

    :param streamdetails: The stream the buffer is for.
    :param stream_channels: Channel count of the stream the audio plays in.
    """
    return decoded_pcm_format(streamdetails, stream_channels)


def _has_single_source_slot(mass: MusicAssistant, streamdetails: StreamDetails) -> bool:
    """Return whether the item's source lets only one stream run at a time."""
    # the exact instance: a lookup by domain may land on a sibling instance's budget
    provider = mass.get_provider(streamdetails.provider, return_unavailable=True)
    return isinstance(provider, MusicProvider) and provider.max_concurrent_streams == 1


def _needs_format_probe(streamdetails: StreamDetails) -> bool:
    """Return whether the source must be probed before a buffer format can be chosen for it."""
    arriving_format = arriving_audio_format(streamdetails)
    return (
        arriving_format.content_type == ContentType.UNKNOWN
        and arriving_format.codec_type == ContentType.UNKNOWN
        and streamdetails.stream_type in (StreamType.HTTP, StreamType.HLS, StreamType.LOCAL_FILE)
        # the parts of a multi-part stream are opened by a concat demuxer of their own
        and isinstance(streamdetails.path, str)
        # a live source is left alone: probing it opens a second session on it
        and not streamdetails.is_realtime
        and streamdetails.media_type
        in (MediaType.TRACK, MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE)
        and not is_dsd_stream(streamdetails)
    )


async def _probe_source_format(
    mass: MusicAssistant,
    streamdetails: StreamDetails,
    source_wait_timeout: float | None,
    wanted: Callable[[], bool] | None = None,
) -> None:
    """
    Detect the arriving format of a source that does not declare it.

    Updates the arriving format of the streamdetails in place, and leaves it untouched
    when the source can not be probed.

    :param mass: The MusicAssistant instance.
    :param streamdetails: The stream details of the source.
    :param source_wait_timeout: Maximum seconds to wait for a free source-stream slot,
        or None to wait without a timeout.
    :param wanted: Tells whether the audio is still wanted, asked once the source may be
        opened; the source is left alone when it is not.
    :raises ProviderStreamLimitError: If the provider has no free slot within the timeout.
    """
    input_path = streamdetails.path
    assert isinstance(input_path, str)  # for type checking
    # the probe opens the source just like the producer does, so it needs a slot as well
    provider = mass.get_provider(streamdetails.provider, return_unavailable=True)
    stream_slot = (
        provider.acquire_stream_slot(source_wait_timeout, queue_id=streamdetails.queue_id)
        if isinstance(provider, MusicProvider)
        else nullcontext()
    )
    async with stream_slot:
        if wanted is not None and not wanted():
            return
        if streamdetails.stream_type == StreamType.HLS:
            try:
                async with asyncio.timeout(AUDIO_PROBE_TIMEOUT):
                    input_path = (await mass.streams.audio.get_hls_substream(input_path)).path
            except Exception as err:  # noqa: BLE001 - the source just stays unprobed
                LOGGER.debug("Unable to resolve HLS substream of %s: %s", streamdetails.uri, err)
                return
        try:
            inputs, pass_fds = await mass.streams.audio.open_local_files(
                streamdetails, [input_path]
            )
        except AudioError as err:
            LOGGER.debug("Unable to open %s to detect its format: %s", streamdetails.uri, err)
            return
        try:
            stream_info = await probe_audio_stream(
                inputs[0],
                streamdetails.extra_input_args,
                pass_fds=pass_fds,
                verify_ssl=streamdetails.verify_ssl,
            )
        finally:
            for fd in pass_fds:
                os.close(fd)
    if stream_info is None:
        LOGGER.debug("Unable to detect the audio format of %s", streamdetails.uri)
        return
    audio_format = arriving_audio_format(streamdetails)
    apply_stream_info(audio_format, stream_info)
    LOGGER.debug("Detected audio format of %s: %s", streamdetails.uri, audio_format)


def _queue_playback_position(
    mass: MusicAssistant, queue_id: str, buffer: AudioBuffer
) -> float | None:
    """
    Return the media second the queue is playing from the given buffer.

    :param mass: The MusicAssistant instance.
    :param queue_id: The queue the buffer was created for.
    :param buffer: The buffer to report the position for.
    :return: The position, or None when the queue is not currently playing this buffer.
    """
    queue = mass.player_queues.get(queue_id)
    if (
        queue is None
        or not queue.active
        or queue.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        or queue.current_item is None
        or queue.current_item.streamdetails is None
        or queue.current_item.streamdetails.buffer is not buffer
    ):
        return None
    return queue.corrected_elapsed_time
