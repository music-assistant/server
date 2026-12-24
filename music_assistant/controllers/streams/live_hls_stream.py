"""
A stream without a length served to a player as a live HLS stream.

A player that takes FLAC only as HLS gets everything without a length that way: the flow
stream, a radio station, a live source, and a queue item that can not declare its length. One
encode runs for the stream, and its fragments are listed in the playlist as they are cut. A
player only ever gets a segment whose audio exists.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import aclosing, suppress
from math import ceil
from typing import TYPE_CHECKING, Final

from music_assistant.controllers.streams.constants import BUFFER_INACTIVITY_TIMEOUT
from music_assistant.controllers.streams.hls_stream import (
    INIT_SEGMENT_NAME,
    SEGMENT_SUFFIX,
    Mp4Splitter,
    fragment_samples,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncGenerator, Callable

    from music_assistant.controllers.streams.mixed_track import MixedTrack

# Seconds of audio in a segment. A segment is listed once its audio exists, and a player asks
# for the playlist again only every segment length, so the encode has to run over two segments
# ahead of a player: 3 seconds keeps that well within the head start of a stream. It also keeps
# the delay behind the source of a stream with a window short, and the first segment well within
# the 10 seconds a Sonos speaker waits for its first answer, also for a station that sends no
# burst.
LIVE_SEGMENT_SECONDS: Final[int] = 3

# Seconds of audio the playlist of a stream with a window lists.
WINDOW_SECONDS: Final[int] = 60

# Seconds of audio kept before the newest segment a player asked for, in a stream without a
# window: a player resumes at the segment it paused in, and it reads ahead of where it plays
# (a Sonos speaker about 1 MB, several segments).
KEPT_BEHIND_SECONDS: Final[int] = 30

# Seconds the first request for a playlist or the init segment waits for the encode to cut it.
FIRST_SEGMENT_WAIT: Final[int] = 8

# Seconds a request waits for the segment that is being cut.
NEXT_SEGMENT_WAIT: Final[int] = 2 * LIVE_SEGMENT_SECONDS

# Seconds a stream runs on and keeps its segments without a request. A player that pauses asks
# for nothing; the queue stops it at its pause timeout, which is shorter than this.
IDLE_TIMEOUT: Final[int] = BUFFER_INACTIVITY_TIMEOUT

# Seconds the stream of a live source runs on without a request. A live source never resumes in
# its stream (a resume gets a new one), and a player that plays it asks for the playlist every
# segment, so a stream nobody asks for is one its player let go.
LIVE_SOURCE_IDLE_TIMEOUT: Final[int] = 30

# Seconds between two looks at whether a waiting request or encode can go on.
_CHECK_INTERVAL: Final[float] = 0.5


class LiveHlsStream:
    """
    A stream without a length as a live HLS stream: the segments cut from its encode so far.

    A stream with a window lists the segments of its last minute and runs with its source, as
    a radio station or a live source does: a pause in it is a stop. A stream without one lists
    every segment since its start (an EVENT playlist) and lets its encode wait for its player,
    so the player resumes where it paused.
    """

    # a live stream is never cut from a track that is mixed with its neighbours
    mix: MixedTrack | None = None

    def __init__(
        self,
        sample_rate: int,
        head_start: float,
        still_wanted: Callable[[], bool],
        logger: logging.Logger,
        window: bool = False,
        idle_timeout: float | None = None,
    ) -> None:
        """
        Initialize the stream, on the first request for its playlist.

        :param sample_rate: Sample rate of the stream.
        :param head_start: Seconds of audio the encode of the stream hands over at once when it
            starts and, in a stream without a window, runs ahead of the newest segment a player
            asked for. It is rounded up to whole segments.
        :param still_wanted: Reports whether the stream is still wanted, as when the playback
            session it belongs to still plays.
        :param logger: Logger for an encode that fails.
        :param window: List only the last minute, and run with the source.
        :param idle_timeout: Seconds the stream runs on without a request, `IDLE_TIMEOUT` when
            not given.
        """
        self.head_start_segments = max(ceil(head_start / LIVE_SEGMENT_SECONDS), 1)
        # whether the encode ended, for good: the playlist lists no more segments
        self.ended = False
        self._sample_rate = sample_rate
        self._window = round(WINDOW_SECONDS / LIVE_SEGMENT_SECONDS) if window else None
        self._still_wanted = still_wanted
        self._idle_timeout = IDLE_TIMEOUT if idle_timeout is None else idle_timeout
        self._logger = logger
        self._init: bytes | None = None
        # the segments kept, and the length of every segment cut, by number
        self._segments: dict[int, bytes] = {}
        self._durations: list[float] = []
        # the playlist lines of every segment cut, kept for a stream without a window
        self._listed = ""
        self._newest_asked = -1
        self._last_request = time.monotonic()
        # whether a player got the playlist with its end
        self._end_listed = False
        self._closed = False
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def head_start_seconds(self) -> int:
        """Return the seconds of audio the encode hands over at once when it starts."""
        return self.head_start_segments * LIVE_SEGMENT_SECONDS

    @property
    def in_use(self) -> bool:
        """Return whether the encode of the stream runs."""
        return not self.ended and self._task is not None and not self._task.done()

    @property
    def played_out(self) -> bool:
        """Return whether a player got the playlist with its end: it asks for it no more."""
        return self._end_listed

    def start(self, encoded: AsyncGenerator[bytes]) -> None:
        """
        Start to cut the segments of the stream from its encode.

        :param encoded: The encode of the stream: FLAC in fragmented MP4, cut into fragments
            of a segment each (see `hls_stream.encoder_args`).
        """
        self._task = asyncio.get_running_loop().create_task(self._produce(encoded))

    def wanted(self) -> bool:
        """Return whether the audio of the stream is still wanted."""
        return not self._closed

    async def playlist(self, connected: Callable[[], bool]) -> str:
        """
        Return the playlist of the segments cut so far, once the first one is.

        In a stream without a window, a player that asked for every listed segment gets it once
        the next one is cut.

        :param connected: Reports whether the player that asks is still there.
        """
        self._last_request = time.monotonic()
        count = len(self._durations)
        if not count:
            await self._wait(
                lambda: bool(self._durations) or self.ended, connected, FIRST_SEGMENT_WAIT
            )
        elif self._window is None and self._newest_asked >= count - 1:
            # a Sonos speaker that resumed a pause takes a playlist that lists no new segment,
            # once it holds every listed one, as the end of the stream
            await self._wait(
                lambda: len(self._durations) > count or self.ended, connected, NEXT_SEGMENT_WAIT
            )
        count = len(self._durations)
        first = max(count - self._window, 0) if self._window is not None else 0
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            f"#EXT-X-TARGETDURATION:{LIVE_SEGMENT_SECONDS}",
            f"#EXT-X-MEDIA-SEQUENCE:{first}",
        ]
        if self._window is None:
            lines.append("#EXT-X-PLAYLIST-TYPE:EVENT")
        lines += ["#EXT-X-INDEPENDENT-SEGMENTS", f'#EXT-X-MAP:URI="{INIT_SEGMENT_NAME}"']
        playlist = "\n".join(lines) + "\n"
        if self._window is None:
            playlist += self._listed
        else:
            playlist += "".join(self._listing(index) for index in range(first, count))
        if self.ended:
            playlist += "#EXT-X-ENDLIST\n"
            self._end_listed = True
        return playlist

    async def init_segment(self, connected: Callable[[], bool]) -> bytes | None:
        """
        Return the init segment of the stream, once the encode wrote it.

        :param connected: Reports whether the player that asks is still there.
        :return: The init segment, or None when the encode ended without one.
        """
        self._last_request = time.monotonic()
        await self._wait(
            lambda: self._init is not None or self.ended, connected, FIRST_SEGMENT_WAIT
        )
        return self._init

    async def segment(self, index: int, connected: Callable[[], bool]) -> bytes | None:
        """
        Return a segment of the stream, waiting for the one that is being cut.

        :param index: Number of the segment, 0 for the first.
        :param connected: Reports whether the player that asks is still there.
        :return: The segment, or None for one that is not kept, or not cut before the encode
            ended.
        """
        self._last_request = time.monotonic()
        count = len(self._durations)
        if self._newest_asked < index <= count:
            self._newest_asked = index
            self._trim()
            self._notify()
        if index == count:
            await self._wait(
                lambda: len(self._durations) > index or self.ended, connected, NEXT_SEGMENT_WAIT
            )
        return self._segments.get(index)

    def close(self) -> None:
        """Give up the segments, and end the encode."""
        self._release()
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()

    async def _produce(self, encoded: AsyncGenerator[bytes]) -> None:
        """
        Cut the segments from the encode, then keep them while a player may ask for them.

        :param encoded: The encode of the stream.
        """
        splitter = Mp4Splitter()
        try:
            async with aclosing(encoded):
                async for chunk in encoded:
                    fragments = splitter.feed(chunk)
                    if self._init is None and splitter.init_complete:
                        self._init = bytes(splitter.init)
                        self._notify()
                    for fragment in fragments:
                        self._add(fragment)
                    if not await self._wait_for_player():
                        break
        except Exception:
            # the player gets the end of the stream, as with any other end of its audio
            self._logger.exception("The encode of a live HLS stream failed")
        finally:
            self.ended = True
            self._notify()
        while self._keeps_running():
            await asyncio.sleep(_CHECK_INTERVAL)
        self._release()

    def _add(self, fragment: bytes) -> None:
        """
        Add the next segment of the stream.

        :param fragment: The fragment of the encode it is.
        """
        index = len(self._durations)
        self._durations.append(fragment_samples(fragment) / self._sample_rate)
        if self._window is None:
            self._listed += self._listing(index)
        self._segments[index] = fragment
        self._trim()
        self._notify()

    def _listing(self, index: int) -> str:
        """
        Return the playlist lines of a segment.

        :param index: Number of the segment.
        """
        return f"#EXTINF:{self._durations[index]:.6f},\n{index}{SEGMENT_SUFFIX}\n"

    def _trim(self) -> None:
        """Give up the segments no player asks for any more."""
        if self._window is not None:
            oldest = len(self._durations) - self._window
        else:
            oldest = self._newest_asked - ceil(KEPT_BEHIND_SECONDS / LIVE_SEGMENT_SECONDS)
        for index in [index for index in self._segments if index < oldest]:
            del self._segments[index]

    async def _wait_for_player(self) -> bool:
        """
        Let the encode of a stream without a window wait while it is its head start ahead.

        That is ahead of the newest segment a player asked for: while a player pauses, the
        encode waits for it.

        :return: Whether the encode goes on.
        """
        while self._keeps_running():
            if (
                self._window is not None
                or len(self._durations) <= self._newest_asked + self.head_start_segments
            ):
                return True
            await self._wait_for_change(_CHECK_INTERVAL)
        return False

    def _keeps_running(self) -> bool:
        """Return whether the stream is still wanted, and a player asked for it lately."""
        return (
            not self._closed
            and self._still_wanted()
            and time.monotonic() - self._last_request < self._idle_timeout
        )

    async def _wait(
        self, done: Callable[[], bool], connected: Callable[[], bool], timeout: float
    ) -> None:
        """
        Wait until something is done, the player left or the stream closed, at most a while.

        :param done: Reports whether what is waited for is done.
        :param connected: Reports whether the player that waits is still there.
        :param timeout: Seconds to wait at most.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while (
            not done() and not self._closed and connected() and (left := deadline - loop.time()) > 0
        ):
            await self._wait_for_change(min(left, _CHECK_INTERVAL))

    async def _wait_for_change(self, timeout: float) -> None:
        """
        Wait until the stream changes, at most a while.

        :param timeout: Seconds to wait at most.
        """
        changed = self._changed
        with suppress(TimeoutError):
            async with asyncio.timeout(timeout):
                await changed.wait()

    def _notify(self) -> None:
        """Wake whoever waits for a change of the stream."""
        self._changed.set()
        self._changed = asyncio.Event()

    def _release(self) -> None:
        """Give up the segments, and end whatever waits for the stream."""
        self._closed = True
        self._segments.clear()
        self._notify()
