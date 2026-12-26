"""
A stream without a length served to a player that reads it in blocks.

Such a player reads a stream as it reads a file: it asks for one part after the other, each
with a Range request that names both ends, and asks again for bytes it got shortly before.
One encode runs for the stream, and every request gets its bytes of that one output.
"""

from __future__ import annotations

import asyncio
import re
from bisect import bisect_right
from collections import deque
from contextlib import aclosing, suppress
from functools import partial
from operator import itemgetter
from typing import TYPE_CHECKING, Final

from aiohttp import web
from music_assistant_models.enums import ContentType

from music_assistant.controllers.streams.constants import DECLARED_STREAM_LENGTH_SECONDS
from music_assistant.controllers.streams.file_stream import is_connected
from music_assistant.helpers.audio import calculate_content_length, wave_header_size
from music_assistant.models.player_protocol import PlaybackQuirk

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncGenerator, Callable

    from music_assistant_models.media_items import AudioFormat

    from music_assistant.controllers.streams.mixed_track import MixedTrack
    from music_assistant.models.player_protocol import PlayerProtocol

# The bytes of the stream kept in memory behind what its encode wrote last, for a player that
# asks for bytes again. A part that starts further ahead of the encode than this is not waited
# for either.
WINDOW_BYTES: Final[int] = 8 * 1024 * 1024

# Seconds the stream runs on without a request that reads it. A player that plays asks for a
# block every few seconds, so a stream nobody reads is one its player let go.
IDLE_TIMEOUT: Final[int] = 30

# The most bytes a stream declares as its size. A player that reads a stream as a file
# counts its bytes as a file's, an old one in 32 bits with a sign.
MAX_DECLARED_BYTES: Final[int] = 2**31 - 1

# The most bytes at the end of the declared size that are answered with zeros. A renderer
# looks there for a tag before it plays, hours before the stream gets that far.
TAIL_PROBE_BYTES: Final[int] = 128 * 1024

# Seconds between two looks at whether the stream, or a request that waits, goes on.
_CHECK_INTERVAL: Final[float] = 0.5

_BLOCK_RANGE: Final = re.compile(r"bytes=(\d+)-(\d+)")


def asked_block(request: web.Request, player: PlayerProtocol) -> range | None:
    """
    Return the part of a stream a request asks for, when its player reads the stream in blocks.

    :param request: The request of the player.
    :param player: The protocol that renders the stream for the player that fetches it.
    :return: The bytes asked for, or None for a request that is answered as for any player:
        one without a Range or with one that is open at either end, a probe, and every
        request of a player without `PlaybackQuirk.READS_STREAMS_IN_BLOCKS`.
    """
    if (
        request.method != "GET"
        or PlaybackQuirk.READS_STREAMS_IN_BLOCKS not in player.playback_quirks
    ):
        return None
    match = _BLOCK_RANGE.fullmatch(request.headers.get("Range", "").strip())
    if match is None or int(match[2]) < int(match[1]):
        return None
    return range(int(match[1]), int(match[2]) + 1)


def declared_block_stream_size(output_format: AudioFormat) -> int:
    """
    Return the size in bytes a stream declares to a player that reads it in blocks.

    That is the audio of DECLARED_STREAM_LENGTH_SECONDS, or fewer whole seconds of audio in a
    format in which those pass MAX_DECLARED_BYTES.

    :param output_format: The format of the stream.
    """
    seconds = min(
        DECLARED_STREAM_LENGTH_SECONDS,
        MAX_DECLARED_BYTES // calculate_content_length(output_format, 1),
    )
    return calculate_content_length(output_format, seconds)


def declared_wav_data_size(output_format: AudioFormat) -> int | None:
    """
    Return the size in bytes the header of a WAV stream declares for its audio.

    For a stream that a player reads in blocks: the header and that audio together are the
    size the stream declares, see `declared_block_stream_size`.

    :param output_format: The format of the stream.
    :return: The size, None for a stream in another format.
    """
    if output_format.content_type != ContentType.WAV:
        return None
    return declared_block_stream_size(output_format) - wave_header_size(output_format)


async def serve_block(
    request: web.Request, blocks: BlockStream | None, part: range, logger: logging.Logger
) -> web.StreamResponse:
    """
    Answer a request for a part of a stream that its player reads in blocks.

    :param request: The request of the player.
    :param blocks: The stream, None when there is none for the request.
    :param part: The bytes asked for.
    :param logger: Logger for what the request is answered with.
    :raises web.HTTPRequestRangeNotSatisfiable: For bytes the stream no longer keeps or does
        not get to, and for any part while no stream runs.
    """
    asked = f"{part.start}-{part.stop - 1}"
    if blocks is None or not blocks.wanted():
        logger.debug("Block %s of %s: refused, its stream does not run", asked, request.path)
        # the stream ends where the player is, so it plays out what it holds
        raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{part.start}"})
    size = blocks.size
    part = range(part.start, min(part.stop, size))
    tail_probe = blocks.is_tail_probe(part)
    if not part or not (tail_probe or blocks.serves(part.start)):
        logger.debug(
            "Block %s of %s: refused, the stream keeps %s-%s of %s bytes",
            asked,
            request.path,
            blocks.window.start,
            blocks.window.stop,
            size,
        )
        raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
    resp = web.StreamResponse(
        status=206,
        headers={
            **blocks.headers,
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {part.start}-{part.stop - 1}/{size}",
        },
    )
    resp.content_length = len(part)
    await resp.prepare(request)
    sent = 0
    if tail_probe:
        await resp.write(bytes(len(part)))
        sent = len(part)
    else:
        async with aclosing(blocks.read(part, partial(is_connected, request))) as chunks:
            async for chunk in chunks:
                try:
                    await resp.write(chunk)
                except ConnectionError:
                    break
                sent += len(chunk)
    logger.debug(
        "Block %s of %s: sent %s of %s bytes%s, the stream keeps %s-%s",
        asked,
        request.path,
        sent,
        len(part),
        " (zeros, the end of the declared size)" if tail_probe else "",
        blocks.window.start,
        blocks.window.stop,
    )
    if sent < len(part):
        # the body stops short of the announced content length, and aiohttp relays the
        # 'Connection: close' we advertise without applying it
        resp.force_close()
    return resp


class BlockStream:
    """
    A stream without a length as the parts a player asks for: the last bytes of its encode.

    The stream runs with its source, whether a player reads it or not, and keeps a window of
    the bytes its encode wrote last. It ends once no request read it for a while.
    """

    # a block stream is never cut from a track that is mixed with its neighbours
    mix: MixedTrack | None = None

    def __init__(
        self,
        declared_size: int,
        headers: dict[str, str],
        still_wanted: Callable[[], bool],
        on_read_out: Callable[[], object],
        logger: logging.Logger,
        window_bytes: int = WINDOW_BYTES,
        idle_timeout: float = IDLE_TIMEOUT,
    ) -> None:
        """
        Initialize the stream, on the first request for its first bytes.

        :param declared_size: The size the stream declares, in bytes.
        :param headers: The response headers every part of the stream is answered with.
        :param still_wanted: Reports whether the stream is still wanted, as when the playback
            session it belongs to still plays.
        :param on_read_out: Called once, when the player read the stream up to the size it
            declares: it asks for no more, while the source goes on.
        :param logger: Logger for an encode that fails.
        :param window_bytes: The bytes kept behind what the encode wrote last.
        :param idle_timeout: Seconds the stream runs on without a request that reads it.
        """
        self.headers = headers
        # whether the encode ended, for good: the stream has its real size
        self.ended = False
        self._declared_size = declared_size
        self._still_wanted = still_wanted
        self._on_read_out: Callable[[], object] | None = on_read_out
        self._logger = logger
        self._window_bytes = window_bytes
        self._idle_timeout = idle_timeout
        self._loop = asyncio.get_running_loop()
        # the bytes kept, each chunk with the offset it ends at: up to what the encode wrote
        self._chunks: deque[tuple[int, bytes]] = deque()
        self._kept_from = 0
        self._written = 0
        self._readers = 0
        self._last_read = self._loop.time()
        self._closed = False
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def in_use(self) -> bool:
        """Return whether the encode of the stream runs."""
        return not self.ended and self._task is not None and not self._task.done()

    @property
    def size(self) -> int:
        """Return the size of the stream in bytes: the declared one until its encode ended."""
        return self._written if self.ended else self._declared_size

    @property
    def window(self) -> range:
        """Return the bytes of the stream that are kept."""
        return range(self._kept_from, self._written)

    def start(self, encoded: AsyncGenerator[bytes]) -> None:
        """
        Start to keep what the encode of the stream writes.

        :param encoded: The encode of the stream, closed when the stream ends.
        """
        # the encode runs its first step here: one that never ran would not give back what
        # it holds when the stream closes
        self._task = self._loop.create_task(self._fill(encoded), eager_start=True)
        self._watch()

    def wanted(self) -> bool:
        """Return whether the audio of the stream is still wanted."""
        return not self._closed

    def serves(self, start: int) -> bool:
        """
        Return whether the stream can answer a part that starts at a byte.

        That is a byte it keeps, or one its encode gets to within the size of the window.

        :param start: Offset of the first byte of the part.
        """
        if self._closed or start < self._kept_from:
            return False
        if self.ended:
            return start < self._written
        return start <= self._written + self._window_bytes

    def is_tail_probe(self, part: range) -> bool:
        """
        Return whether a part is a look at the last bytes of the declared size.

        That is a part ahead of what the encode wrote: the last block of a player that read
        the stream up to there gets its audio.

        :param part: The bytes asked for.
        """
        return (
            not self.ended
            and part.stop == self._declared_size
            and 0 < len(part) <= TAIL_PROBE_BYTES
            and part.start > self._written
        )

    async def read(self, part: range, connected: Callable[[], bool]) -> AsyncGenerator[bytes]:
        """
        Yield the bytes of a part of the stream, waiting for those its encode has not written.

        The part ends short when the stream ends before it, when the player left, or when its
        bytes left the window before they were read. A part read up to the size the stream
        declares reports the stream as read out.

        :param part: The bytes asked for.
        :param connected: Reports whether the player that asks is still there.
        """
        position = part.start
        self._readers += 1
        try:
            while position < part.stop:
                if data := self._kept(position, part.stop):
                    position += len(data)
                    yield data
                elif position < self._kept_from or self._closed or self.ended or not connected():
                    return
                else:
                    await self._wait_for_change()
            if position == self._declared_size and self._on_read_out is not None:
                self._logger.info(
                    "A stream that is read in blocks was read up to the %s bytes it declares",
                    self._declared_size,
                )
                on_read_out, self._on_read_out = self._on_read_out, None
                on_read_out()
        finally:
            self._readers -= 1
            self._last_read = self._loop.time()

    def close(self) -> None:
        """Give up the kept bytes, and end the encode."""
        if self._closed:
            return
        self._closed = True
        self._chunks.clear()
        self._kept_from = self._written
        self._notify()
        if self._task is not None:
            self._task.cancel()

    def _watch(self) -> None:
        """Close the stream once it is no longer wanted or read, and look again in a moment."""
        # a timer, as a silent source writes nothing for the stream to notice it by
        if self._closed:
            return
        if self._still_wanted() and (
            self._readers > 0 or self._loop.time() - self._last_read < self._idle_timeout
        ):
            self._loop.call_later(_CHECK_INTERVAL, self._watch)
        else:
            self.close()

    async def _fill(self, encoded: AsyncGenerator[bytes]) -> None:
        """
        Add what the encode writes to the window, until it ends.

        :param encoded: The encode of the stream.
        """
        try:
            async with aclosing(encoded):
                async for chunk in encoded:
                    self._written += len(chunk)
                    self._chunks.append((self._written, chunk))
                    while self._chunks[0][0] <= self._written - self._window_bytes:
                        self._kept_from = self._chunks.popleft()[0]
                    self._notify()
        except Exception:
            # the player gets the end of the stream, as with any other end of its audio
            self._logger.exception("The encode of a stream that is read in blocks failed")
        finally:
            self.ended = True
            self._notify()

    def _kept(self, position: int, stop: int) -> bytes:
        """
        Return the kept bytes from a position up to the end of their chunk, or a stop before it.

        :param position: Offset of the first byte.
        :param stop: Offset to stop at.
        :return: The bytes, none when the position is not kept.
        """
        if not self._kept_from <= position < self._written:
            return b""
        # looked up, as a scan of the window for every chunk holds the event loop when a
        # player reads far behind the encode
        end, chunk = self._chunks[bisect_right(self._chunks, position, key=itemgetter(0))]
        start = end - len(chunk)
        return chunk[position - start : stop - start]

    async def _wait_for_change(self) -> None:
        """Wait until the stream changes, at most a moment."""
        changed = self._changed
        with suppress(TimeoutError):
            async with asyncio.timeout(_CHECK_INTERVAL):
                await changed.wait()

    def _notify(self) -> None:
        """Wake whoever waits for a change of the stream."""
        self._changed.set()
        self._changed = asyncio.Event()
