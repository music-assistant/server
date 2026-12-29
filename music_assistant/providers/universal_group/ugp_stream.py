"""
Implementation of a Stream for the Universal Group Player.

Stream handler for Universal Groups, managing audio distribution to group members.
Essentially, it multicasts an audio source to multiple client streams, allowing individual
filter_params for each client.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat

    from music_assistant.helpers.dsp import ComplexFilter

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.controllers.streams.constants import (
    STREAM_HEAD_START,
    PacingProfile,
    output_pacing_args,
)
from music_assistant.helpers.audio import audio_source_head_start
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.helpers.util import empty_queue
from music_assistant.models.media_capabilities import AudioSourceRefusedError

from .constants import IDLE_GRACE_SECONDS, MEMBER_WAIT_SECONDS, STREAM_CHUNK_SECONDS

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.providers.ugp_stream")


@dataclass(eq=False)
class _Subscriber:
    """A subscriber of the stream of a group, with the audio it has yet to take."""

    name: str
    queue: asyncio.Queue[bytes]
    # whether the stream plays on without waiting for this subscriber
    left_behind: bool = False


class UGPStream:
    """
    Implementation of a Stream for the Universal Group Player.

    Stream handler for Universal Groups, managing audio distribution to group members.
    Essentially, it multicasts an audio source to multiple client streams, allowing individual
    filter_params for each client.
    """

    def __init__(
        self,
        audio_source: AsyncGenerator[bytes],
        audio_format: AudioFormat,
        base_pcm_format: AudioFormat,
        queue_id: str | None,
        session_id: str | None,
        pacing: PacingProfile = PacingProfile.BUFFERED,
        announcement: bool = False,
    ) -> None:
        """
        Initialize UGP Stream.

        :param audio_source: The audio the group plays.
        :param audio_format: Format of that audio.
        :param base_pcm_format: PCM format the stream hands to its subscribers.
        :param queue_id: The queue the audio comes from, if any.
        :param session_id: The playback session the audio belongs to, if any.
        :param pacing: The kind of source the audio comes from.
        :param announcement: Whether the audio is an announcement, which a member that comes
            late gets from its start.
        """
        self.audio_source = audio_source
        self.input_format = audio_format
        self.base_pcm_format = base_pcm_format
        self.queue_id = queue_id
        self.session_id = session_id
        self.pacing = pacing
        self.announcement = announcement
        self.subscribers: list[_Subscriber] = []
        self._task: asyncio.Task[None] | None = None
        self._done: asyncio.Event = asyncio.Event()
        # what was handed out last, for a member that comes late: an announcement from its
        # start, for as long as the group waits for its members to play
        kept_seconds = STREAM_HEAD_START[pacing] + (IDLE_GRACE_SECONDS if announcement else 0)
        self._last_chunks: deque[bytes] = deque(maxlen=round(kept_seconds / STREAM_CHUNK_SECONDS))
        self._chunks_handed_out = 0
        self._first_chunk_at = 0.0
        # player ids of the members that had the stream to its end
        self._finished_members: set[str] = set()

    @property
    def done(self) -> bool:
        """Return if this stream is already done."""
        return self._done.is_set() and self._task is not None and self._task.done()

    def has_audio_for(self, player_id: str | None) -> bool:
        """
        Return whether a member that asks for this stream now gets audio.

        After the stream ended by itself, a member that did not have it to its end still gets
        what the others have left to play, or the whole of an announcement.

        :param player_id: Player id of the member, without which it gets nothing after the end.
        """
        if not self._done.is_set():
            return True
        # a player may ask again once its connection ends, long before it played all it got
        return bool(player_id and player_id not in self._finished_members and self._late_start())

    async def stop(self) -> None:
        """Stop/cancel the stream."""
        self._last_chunks.clear()
        if self._done.is_set():
            return
        if self._task and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        self._done.set()

    async def subscribe_raw(
        self, member: str | None = None, player_id: str | None = None
    ) -> AsyncGenerator[bytes]:
        """
        Subscribe to the raw/unaltered audio stream.

        The returned stream has the format `self.base_pcm_format`. A subscriber that comes late
        starts where the others are, or at the start of an announcement (see `has_audio_for` for
        one that comes after the end). While other subscribers take their audio, a subscriber
        that stops taking its own misses what plays meanwhile, and goes on with what plays once
        it takes audio again. While no subscriber takes audio, the stream waits.

        :param member: Name of the member that takes the stream, for the log.
        :param player_id: Player id of the member that takes the stream.
        """
        if not self.has_audio_for(player_id):
            return
        # start the runner as soon as the (first) client connects
        if not self._task:
            self._task = asyncio.create_task(self._runner())
        late_start = self._late_start()
        # a player that reads at playback speed never catches up, so what it starts with
        # stays in its queue
        subscriber = _Subscriber(member or "A member", asyncio.Queue(10 + len(late_start)))
        for chunk in late_start:
            subscriber.queue.put_nowait(chunk)
        if self._chunks_handed_out:
            LOGGER.debug(
                "%s comes late to the stream of its group and starts %.1f seconds back",
                subscriber.name,
                len(late_start) * STREAM_CHUNK_SECONDS,
            )
        if self._done.is_set():
            subscriber.queue.shutdown()
        try:
            self.subscribers.append(subscriber)
            while True:
                yield await subscriber.queue.get()
        except asyncio.QueueShutDown:
            # the stream is over
            if player_id:
                self._finished_members.add(player_id)
        finally:
            self.subscribers.remove(subscriber)
            empty_queue(subscriber.queue)

    async def get_stream(
        self,
        output_format: AudioFormat,
        filter_params: Sequence[str | ComplexFilter] | None = None,
        head_start_s: float = 0,
        member: str | None = None,
        player_id: str | None = None,
        *,
        zero_wav_data_size: bool = False,
    ) -> AsyncGenerator[bytes]:
        """
        Subscribe to the client specific audio stream.

        :param output_format: The format to encode the audio in.
        :param filter_params: The filters to apply to the audio, if any.
        :param head_start_s: Seconds of silence the stream starts with and keeps ahead of real
            time (see `audio_source_head_start`); 0 sends the audio as it comes.
        :param member: Name of the member that takes the stream, for the log.
        :param player_id: Player id of the member that takes the stream.
        :param zero_wav_data_size: Declare the unknown WAV data size as zero instead of
            0xFFFFFFFF.
        """
        audio_input = self.subscribe_raw(member, player_id)
        if head_start_s:
            audio_input = audio_source_head_start(audio_input, self.base_pcm_format, head_start_s)
        # start the runner as soon as the (first) client connects
        async for chunk in get_ffmpeg_stream(
            audio_input=audio_input,
            input_format=self.base_pcm_format,
            output_format=output_format,
            filter_params=filter_params,
            zero_wav_data_size=zero_wav_data_size,
        ):
            yield chunk

    def _late_start(self) -> list[bytes]:
        """Return the audio a member that subscribes now starts with, before what is to come."""
        chunks = list(self._last_chunks)
        if self.announcement:
            return chunks
        # how far the stream runs ahead of what the others play follows from the time, as a
        # member that reads at playback speed holds it back
        elapsed = asyncio.get_running_loop().time() - self._first_chunk_at
        ahead = self._chunks_handed_out - round(elapsed / STREAM_CHUNK_SECONDS)
        return chunks[-ahead:] if ahead > 0 else []

    async def _runner(self) -> None:
        """Run the stream for the given audio source."""
        pcm_format = self.base_pcm_format
        frame_size = pcm_format.channels * (pcm_format.bit_depth // 8)
        stopped = False
        try:
            await asyncio.sleep(0.25)  # small delay to allow subscribers to connect
            async for chunk in get_ffmpeg_stream(
                audio_input=self.audio_source,
                input_format=self.input_format,
                output_format=pcm_format,
                # whole frames per chunk, so a subscriber that misses chunks stays on a frame
                chunk_size=int(pcm_format.sample_rate * STREAM_CHUNK_SECONDS) * frame_size,
                # the flow source carries no pacing of its own, so this is the single point
                # that keeps the members from running far ahead, at the flow route's pace.
                # See the usage policy note in the streams constants.
                extra_input_args=output_pacing_args(self.pacing),
            ):
                if not self._chunks_handed_out:
                    self._first_chunk_at = asyncio.get_running_loop().time()
                # kept before it is handed over: a member that comes while the stream waits for
                # another one starts with it
                self._last_chunks.append(chunk)
                self._chunks_handed_out += 1
                await asyncio.gather(
                    *[self._hand_over(subscriber, chunk) for subscriber in self.subscribers],
                    return_exceptions=True,
                )
        except asyncio.CancelledError:
            LOGGER.debug("UGP stream runner cancelled")
            stopped = True
            raise
        except AudioSourceRefusedError:
            # the streams controller logs a source refusing this group itself
            pass
        except Exception as err:
            LOGGER.error("UGP stream runner error: %s", err, exc_info=err)
        finally:
            for subscriber in self.subscribers:
                # a subscriber first gets the audio it has queued, unless the stream is stopped
                subscriber.queue.shutdown(immediate=stopped)
            self._done.set()

    async def _hand_over(self, subscriber: _Subscriber, chunk: bytes) -> None:
        """
        Hand a chunk to a subscriber, without waiting long for one that stopped taking its audio.

        Such a subscriber is only waited for while no other subscriber takes audio.

        :param subscriber: The subscriber to hand the chunk to.
        :param chunk: The audio to hand over.
        """
        if subscriber.left_behind:
            if subscriber.queue.full():
                # it misses this audio
                return
            subscriber.left_behind = False
            LOGGER.info("%s takes the audio of its group again", subscriber.name)
        while True:
            try:
                async with asyncio.timeout(MEMBER_WAIT_SECONDS):
                    await subscriber.queue.put(chunk)
            except TimeoutError:
                if any(
                    not other.queue.full() for other in self.subscribers if other is not subscriber
                ):
                    break
                # no other subscriber takes audio either: the stream waits until one does
            else:
                return
        subscriber.left_behind = True
        LOGGER.info(
            "%s stopped taking the audio of its group, which plays on without it",
            subscriber.name,
        )
