"""Run PCM audio through a filter chain that can be replaced while the audio plays."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Final

from music_assistant_models.enums import ContentType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat

from .ffmpeg import FFMpeg
from .util import close_async_generator

if TYPE_CHECKING:
    from .dsp import ComplexFilter

LOGGER = logging.getLogger(__name__)

# the new chain is fed this much of the input again, so its filters have settled by the
# sample it takes over at
HANDOVER_REPLAY_SECONDS: Final = 1.0
# how long the crossfade from the old chain to the new one lasts
HANDOVER_CROSSFADE_SECONDS: Final = 0.02
# how long a handover waits for the new chain's first output before it gives up on it
_HANDOVER_START_TIMEOUT_SECONDS: Final = 5.0
# how long a new chain that runs gets to land, counted while the output is read, before its
# handover fails. A chain that keeps up lands once it has filtered the replay and the input
# written since, well within a second
_HANDOVER_LAND_TIMEOUT_SECONDS: Final = 3.0
# how long the output stays unread, with no read waiting for audio, before a handover takes
# it that nothing reads it. A reader that plays reads several times within this
_HANDOVER_IDLE_SECONDS: Final = 1.0
# how long a read holds the playing chain's output back once, and how much of it, so that a
# new chain covers the crossfade when no audio is buffered ahead. It bounds the latency a
# new chain may add and still land on input that arrives as it plays, and stays below the
# shortest head start a player holds
_HANDOVER_HOLD_SECONDS: Final = 0.5
# how long a handover waits for an earlier chain to land before it replaces that chain
_HANDOVER_LAND_WAIT_SECONDS: Final = 1.0
# how long a chain that failed gets to exit, so its log and exit code tell the error
_FAILED_START_EXIT_SECONDS: Final = 1
_READ_SIZE: Final = 65536


class FilterHandover:
    """
    Filter a PCM stream with a chain that can be replaced while the audio plays.

    One filter process runs, two during a handover. Output frame i belongs to input frame i,
    and the output is as long as the input. The output is 32 bit float PCM at the input's
    rate and channels.
    """

    def __init__(
        self,
        input_format: AudioFormat,
        filter_params: Sequence[str | ComplexFilter],
        logger: logging.Logger = LOGGER,
    ) -> None:
        """
        Initialize the handover, which runs once started.

        :param input_format: The PCM format written to it.
        :param filter_params: The filter chain it starts with.
        :param logger: Logger for a handover that fails.
        """
        self.input_format = input_format
        self.output_format = AudioFormat(
            content_type=ContentType.PCM_F32LE,
            sample_rate=input_format.sample_rate,
            bit_depth=32,
            channels=input_format.channels,
        )
        self.logger = logger
        self._in_frame_size = input_format.bit_depth // 8 * input_format.channels
        self._out_frame_size = self.output_format.bit_depth // 8 * self.output_format.channels
        self._crossfade_frames = round(HANDOVER_CROSSFADE_SECONDS * input_format.sample_rate)
        self._active = self._process(filter_params)
        self._playing_chain = list(filter_params)
        self._next: _FilterProcess | None = None
        self._next_chain: Sequence[str | ComplexFilter] = ()
        self._handovers = 0
        # set by the next call of hand_over, which ends the waits of the calls before it
        self._newer = asyncio.Event()
        # the calls of hand_over that are starting their chain, kept so they are not dropped
        self._starting: set[asyncio.Task[_FilterProcess | None]] = set()
        self._carry = b""
        self._in_frames = 0
        self._padded = 0
        self._history: deque[bytes] = deque()
        self._history_start = 0
        self._input_ended = False
        self._closed = False
        self._handover_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._closing: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Start the filter process."""
        # under the lock, so a handover finds the process it replaces running
        async with self._handover_lock:
            await self._active.start()

    async def write(self, pcm: bytes) -> None:
        """
        Write input, waiting while the playing filter process is behind.

        :raises AudioError: When the playing filter process stopped taking input.
        """
        if self._input_ended or self._closed:
            return
        if self._active.input_closed:
            # nothing reads or replays input any more, so none is kept
            raise AudioError("The filter process stopped while the stream plays")
        pcm = self._carry + pcm
        whole = len(pcm) - len(pcm) % self._in_frame_size
        pcm, self._carry = pcm[:whole], pcm[whole:]
        if not pcm:
            return
        self._history.append(pcm)
        self._in_frames += whole // self._in_frame_size
        for process in (self._active, self._next):
            if process is not None:
                process.feed(pcm)
        while True:
            active = self._active
            if active.input_closed and not self._closed:
                raise AudioError("The filter process stopped while the stream plays")
            if active.fed.is_set():
                return
            await active.fed.wait()

    async def write_eof(self) -> None:
        """End the input, dropping a handover that has not landed yet."""
        if self._input_ended:
            return
        self._input_ended = True
        if self._next is not None:
            self._retire(self._next)
            self._next = None
        self._active.feed(None)

    async def read(self, size: int) -> bytes:
        """
        Return up to `size` bytes of output as it comes, b"" at the end.

        Data is never lost when the read is cancelled.
        """
        frames = max(1, size // self._out_frame_size)
        async with self._read_lock:
            while True:
                active = self._active
                await active.fill(1)
                if active is not self._active:
                    # replaced by a handover before any input was written
                    continue
                if len(active.output) < self._out_frame_size:
                    return await self._finish(frames)
                upcoming = self._next
                if upcoming is not None and upcoming.produced_audio and upcoming.land_by is None:
                    # its time to land counts from the first read that finds it
                    upcoming.land_by = asyncio.get_running_loop().time() + (
                        _HANDOVER_LAND_TIMEOUT_SECONDS
                    )
                    await self._hold_back(active, upcoming)
                if (data := await self._try_hand_over(active)) is None:
                    data = self._emit(active, frames)
                if data:
                    return data

    async def readexactly(self, size: int) -> bytes:
        """Return at least `size` bytes of output, less only at the end."""
        data = bytearray()
        while len(data) < size:
            if not (chunk := await self.read(size - len(data))):
                break
            data.extend(chunk)
        return bytes(data)

    async def iter_stream(self, audio_input: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        """
        Filter an audio stream, closing the handover when the stream ends.

        :param audio_input: The PCM stream to filter, closed when filtering stops early.
        :raises AudioError: When the filter process stops before the end of the input.
        """
        feeder = asyncio.create_task(self._feed(audio_input))
        try:
            while data := await self.read(_READ_SIZE):
                yield data
            if not self._input_ended:
                raise AudioError("The filter process stopped before the end of the stream")
            await feeder
        finally:
            if not feeder.done():
                feeder.cancel()
                with suppress(asyncio.CancelledError):
                    await feeder
            await self.close()

    async def hand_over(self, filter_params: Sequence[str | ComplexFilter]) -> int | None:
        """
        Play another filter chain from now on, crossfading to it at one exact frame.

        Returns once the new chain plays, or with the new chain left to land at the next read
        when nothing read the output meanwhile. A call made while another one waits replaces
        it, so only the newest chain starts, also when the caller of the newest call is
        cancelled. A chain that started before it and has not landed gets a second more to
        land, then the newest chain replaces it. The chain that plays already is kept as it
        is. Before any input was written the new chain replaces the current one without a
        crossfade. Once the input has ended the current chain plays to the end.

        :param filter_params: The filter chain to play.
        :return: The input frame the chain plays from: where the crossfade to it started, also
            when it plays already, or where the output is read on when the chain was left to
            land. None when no crossfade to it started.
        :raises AudioError: When the process of the new chain cannot start, produces no audio
            or does not catch up with the stream in time, the old one then keeps playing.
        """
        self._handovers += 1
        handover = self._handovers
        self._newer.set()
        self._newer = newer = asyncio.Event()
        # shielded, as the calls before this one gave way to it: its chain starts also when
        # its caller is cancelled. Started at once, so that calls keep the order they came in
        starting = asyncio.Task(
            self._start_newest(handover, newer, filter_params), eager_start=True
        )
        self._starting.add(starting)
        starting.add_done_callback(self._starting.discard)
        process = await asyncio.shield(starting)
        if process is None:
            plays = handover == self._handovers and list(filter_params) == self._playing_chain
            return self._active.landed_at if plays else None
        # outside the lock, so a newer call replaces a chain that has not landed
        waited = 0.0
        while not (process.settled.is_set() or newer.is_set()):
            position = self._active.position
            await _wait_for_either(process.settled, newer, _HANDOVER_IDLE_SECONDS)
            waited += _HANDOVER_IDLE_SECONDS
            if process.settled.is_set() or newer.is_set() or self._active.position != position:
                continue
            if not self._read_lock.locked() or waited >= _HANDOVER_LAND_TIMEOUT_SECONDS:
                # a chain only lands in a read, and nothing reads the output. Its time to
                # land, and the hold, start over once the output is read again
                process.land_by = None
                return self._active.position
        if self._active is process:
            return process.landed_at
        if handover != self._handovers or self._input_ended or self._closed:
            return None
        raise AudioError("The new filter chain did not catch up with the stream")

    async def close(self) -> None:
        """Close every filter process, waiting until they have stopped."""
        self._closed = True
        self._retire(self._active)
        if self._next is not None:
            self._retire(self._next)
            self._next = None
        if self._closing:
            # the close tasks go on when the caller is cancelled, which a gather would cancel
            await asyncio.wait(self._closing)

    def _process(self, filter_params: Sequence[str | ComplexFilter]) -> _FilterProcess:
        """Return a filter process for a chain, not yet started."""
        ffmpeg = FFMpeg(
            audio_input="-",
            input_format=self.input_format,
            output_format=self.output_format,
            filter_params=list(filter_params),
            collect_log_history=True,
        )
        return _FilterProcess(ffmpeg, self._out_frame_size, self.logger)

    async def _start_newest(
        self, handover: int, newer: asyncio.Event, filter_params: Sequence[str | ComplexFilter]
    ) -> _FilterProcess | None:
        """
        Start the chain of a call of hand_over, unless a newer call came or nothing changes.

        :param handover: The number of the call.
        :param newer: Set once a newer call came.
        :param filter_params: The filter chain to play.
        :return: The process once it runs, None when the handover has nothing to land on.
        """
        async with self._handover_lock:
            if handover != self._handovers:
                return None
            if (upcoming := self._next) is not None:
                await _wait_for_either(upcoming.settled, newer, _HANDOVER_LAND_WAIT_SECONDS)
                if handover != self._handovers:
                    return None
            if self._next is None and list(filter_params) == self._playing_chain:
                return None
            return await self._start_next(filter_params)

    async def _hold_back(self, active: _FilterProcess, upcoming: _FilterProcess) -> None:
        """Hand nothing out until the next process covers the crossfade, for a short while."""
        most = int(_HANDOVER_HOLD_SECONDS * self.input_format.sample_rate)
        # the playing process is read on meanwhile, so that the input keeps reaching both
        reader = asyncio.create_task(active.fill(most))
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(_HANDOVER_HOLD_SECONDS):
                    await upcoming.reach(active.position + self._crossfade_frames)
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    async def _try_hand_over(self, active: _FilterProcess) -> bytes | None:
        """
        Crossfade to the next process once it holds the output from the current frame on.

        :return: The crossfaded output, None while no handover lands.
        """
        import numpy as np  # noqa: PLC0415

        if (upcoming := self._next) is None:
            return None
        position = active.position
        upcoming.skip_to(position)
        if upcoming.eof:
            # the input has not ended, so a chain that has ended failed, whatever it put out
            self.logger.warning("A new filter chain ended early, the current one keeps playing")
            self._retire(upcoming)
            self._next = None
            return None
        if upcoming.position > position or upcoming.end < position + self._crossfade_frames:
            land_by = upcoming.land_by
            if land_by is not None and asyncio.get_running_loop().time() >= land_by:
                self.logger.warning(
                    "A new filter chain did not catch up with the stream, the current one keeps playing"
                )
                self._retire(upcoming)
                self._next = None
            return None
        await active.fill(self._crossfade_frames)
        if self._next is not upcoming or active.position != position:
            return None
        frames = min(
            self._crossfade_frames,
            len(active.output) // self._out_frame_size,
            self._in_frames - position,
        )
        if frames < self._crossfade_frames:
            # the input is about to end, which the current chain plays out
            return None
        channels = self.output_format.channels
        old = np.frombuffer(active.take(frames), dtype=np.float32).reshape(-1, channels)
        new = np.frombuffer(upcoming.take(frames), dtype=np.float32).reshape(-1, channels)
        ramp = ((np.arange(frames, dtype=np.float32) + 0.5) / frames)[:, None]
        self._active, self._next = upcoming, None
        upcoming.landed_at = position
        self._playing_chain = list(self._next_chain)
        upcoming.settled.set()
        upcoming.stop_reading_ahead()
        self._retire(active)
        self._trim_history()
        return (old * (1 - ramp) + new * ramp).astype(np.float32).tobytes()

    async def _start_next(
        self, filter_params: Sequence[str | ComplexFilter]
    ) -> _FilterProcess | None:
        """
        Start the process of a handover, holding the handover lock.

        :return: The process once it runs, None when the handover has nothing to land on.
        """
        if self._input_ended or self._closed:
            return None
        if self._next is not None:
            self._retire(self._next)
            self._next = None
        process = self._process(filter_params)
        try:
            await process.start()
        except OSError as err:
            # the system could not start the process (no file handles, no memory left)
            self._retire(process)
            raise AudioError(f"The new filter chain could not start: {err}") from err
        except BaseException:
            self._retire(process)
            raise
        if self._input_ended or self._closed:
            self._retire(process)  # type: ignore[unreachable]
            return None
        if not self._history:
            # nothing was written yet, so the new chain plays from the first frame on
            self._retire(self._active)
            self._active = process
            self._playing_chain = list(filter_params)
            return None
        # the history is trimmed while the process starts, so it is only read now
        process.start_at(self._history_start)
        for pcm in self._history:
            process.feed(pcm)
        process.read_ahead()
        self._next = process
        self._next_chain = filter_params
        with suppress(TimeoutError):
            async with asyncio.timeout(_HANDOVER_START_TIMEOUT_SECONDS):
                await process.produced.wait()
        if process.retired and (self._input_ended or self._closed):
            # the input ended or the handover was closed while the chain started
            return None  # type: ignore[unreachable]
        if not process.produced_audio:
            if process.eof:
                with suppress(TimeoutError):
                    await process.ffmpeg.wait_with_timeout(_FAILED_START_EXIT_SECONDS)
            if self._next is process:
                self._retire(process)
                self._next = None
            log_tail = "\n".join(list(process.ffmpeg.log_history)[-5:])
            raise AudioError(f"The new filter chain produced no audio:\n{log_tail}")
        return process

    def _emit(self, active: _FilterProcess, frames: int) -> bytes:
        """Take output of the playing process, none past the input written."""
        data = active.take(min(frames, self._in_frames - active.position))
        if not data:
            # a filter that flushes more than it was given, after the input ended
            active.skip_to(active.end)
        self._trim_history()
        return data

    async def _finish(self, frames: int) -> bytes:
        """
        Return silence up to the input's length once the filter process has ended.

        :raises AudioError: When the filter process failed with output still missing.
        """
        if self._next is not None:
            self._retire(self._next)
            self._next = None
        if not self._input_ended:
            return b""
        missing = self._in_frames - self._active.position - self._padded
        frames = min(frames, missing)
        if frames <= 0:
            return b""
        if not self._closed:
            with suppress(TimeoutError):
                await self._active.ffmpeg.wait_with_timeout(_FAILED_START_EXIT_SECONDS)
            if self._active.ffmpeg.returncode:
                raise AudioError("The filter process failed before the end of the stream")
        self._padded += frames
        return bytes(frames * self._out_frame_size)

    def _trim_history(self) -> None:
        """Drop the input that lies further back than a handover replays."""
        keep_from = self._active.position - int(
            HANDOVER_REPLAY_SECONDS * self.input_format.sample_rate
        )
        while self._history:
            frames = len(self._history[0]) // self._in_frame_size
            if self._history_start + frames > keep_from:
                break
            self._history.popleft()
            self._history_start += frames

    def _retire(self, process: _FilterProcess) -> None:
        """Close a filter process in the background, off the audio path."""
        if process.retired:
            return
        process.retired = True
        process.produced.set()
        process.grown.set()
        process.settled.set()
        task = asyncio.create_task(process.close())
        self._closing.add(task)
        task.add_done_callback(self._on_closed)

    def _on_closed(self, task: asyncio.Task[None]) -> None:
        """Forget a filter process that has stopped, logging a close that failed."""
        self._closing.discard(task)
        if not task.cancelled() and (err := task.exception()) is not None:
            self.logger.warning("Could not close a filter process: %s", err)

    async def _feed(self, audio_input: AsyncGenerator[bytes]) -> None:
        """Write a stream to the handover, ending its input when the stream ends."""
        exhausted = False
        try:
            async for chunk in audio_input:
                await self.write(chunk)
            exhausted = True
        finally:
            await self.write_eof()
            if not exhausted:
                await close_async_generator(audio_input)


class _FilterProcess:
    """One filter process of a handover, with its queued input and its unread output."""

    def __init__(self, ffmpeg: FFMpeg, frame_size: int, logger: logging.Logger) -> None:
        """Initialize the process, which belongs to input frame 0 until told otherwise."""
        self.ffmpeg = ffmpeg
        self.frame_size = frame_size
        self.logger = logger
        # the input frame the first unread output frame belongs to
        self.position = 0
        self.output = bytearray()
        self.eof = False
        self.produced_audio = False
        self.retired = False
        # the event loop time the process has to land by, set once the output is read
        self.land_by: float | None = None
        # the input frame the crossfade to the process started at, once it landed
        self.landed_at: int | None = None
        # set once the process has produced audio, ended or was retired
        self.produced = asyncio.Event()
        # set once a handover to the process landed or the process was retired
        self.settled = asyncio.Event()
        # set whenever more output was read, the process ended or was retired
        self.grown = asyncio.Event()
        # set while no written input waits to reach the process
        self.fed = asyncio.Event()
        self.fed.set()
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._feeder: asyncio.Task[None] | None = None
        self._reader: asyncio.Task[None] | None = None

    @property
    def end(self) -> int:
        """Return the input frame after the last output frame read so far."""
        return self.position + len(self.output) // self.frame_size

    @property
    def input_closed(self) -> bool:
        """Return True once the task that writes the input has ended."""
        return self._feeder is not None and self._feeder.done()

    async def start(self) -> None:
        """Start the process and the task that writes its input."""
        await self.ffmpeg.start()
        self._feeder = asyncio.create_task(self._feed())

    def start_at(self, frame: int) -> None:
        """Make the first input frame written to the process belong to `frame`."""
        self.position = frame

    def feed(self, pcm: bytes | None) -> None:
        """Queue input for the process, None to end it."""
        self.fed.clear()
        self._queue.put_nowait(pcm)

    async def fill(self, frames: int) -> None:
        """Read from the process until `frames` frames wait unread, or it has ended."""
        while not self.eof and len(self.output) < frames * self.frame_size:
            if data := await self.ffmpeg.read(_READ_SIZE):
                self.output.extend(data)
                self.produced_audio = True
            else:
                self.eof = True
            self.produced.set()
            self.grown.set()

    async def reach(self, frame: int) -> None:
        """Wait until the output read so far reaches an input frame, or no more will come."""
        while self.end < frame and not (self.eof or self.retired):
            self.grown.clear()
            await self.grown.wait()

    def read_ahead(self) -> None:
        """Keep reading the output in the background, until stop_reading_ahead."""
        self._reader = asyncio.create_task(self._read_ahead())

    def stop_reading_ahead(self) -> None:
        """Stop reading in the background, keeping what was read."""
        if self._reader is not None:
            self._reader.cancel()
            self._reader = None

    def take(self, frames: int) -> bytes:
        """Remove up to `frames` whole frames from the unread output and return them."""
        size = min(frames * self.frame_size, len(self.output))
        size -= size % self.frame_size
        if size <= 0:
            return b""
        data = bytes(self.output[:size])
        del self.output[:size]
        self.position += size // self.frame_size
        return data

    def skip_to(self, frame: int) -> None:
        """Drop the unread output before an input frame."""
        if frame > self.position:
            self.take(frame - self.position)

    async def close(self) -> None:
        """Stop the tasks of the process and close it."""
        self.stop_reading_ahead()
        if self._feeder is not None:
            self._feeder.cancel()
            try:
                await self._feeder
            except asyncio.CancelledError, BrokenPipeError, ConnectionResetError:
                pass
            except Exception:
                self.logger.exception("Writing to a filter process failed")
        await self.ffmpeg.close()

    async def _read_ahead(self) -> None:
        """Read the output until the process ends."""
        while not self.eof:
            await self.fill(len(self.output) // self.frame_size + 1)

    async def _feed(self) -> None:
        """Write the queued input to the process."""
        try:
            while (pcm := await self._queue.get()) is not None:
                await self.ffmpeg.write(pcm)
                if self._queue.empty():
                    self.fed.set()
            await self.ffmpeg.write_eof()
        finally:
            self.fed.set()


async def _wait_for_either(first: asyncio.Event, second: asyncio.Event, timeout: float) -> None:
    """Wait until one of two events is set, at most for a timeout."""
    waits = [asyncio.ensure_future(event.wait()) for event in (first, second)]
    try:
        await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()
