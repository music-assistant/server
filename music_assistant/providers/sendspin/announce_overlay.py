"""
An announcement clip mixed over the audio of a Sendspin playback session.

The overlay sits at a fixed place in the session audio. Every chunk the session produces
passes through it: the music is turned down, the clip is added on top, and the music
comes back up after it. The clip is wrapped in ducked silence, see
music_assistant.helpers.announcements.
"""

from __future__ import annotations

import asyncio
import math
from contextlib import suppress
from typing import TYPE_CHECKING

import numpy as np

from music_assistant.helpers.announcements import (
    ANNOUNCEMENT_DUCK_DB,
    ANNOUNCEMENT_DUCK_LEAD_S,
    ANNOUNCEMENT_DUCK_TAIL_S,
)
from music_assistant.helpers.audio import resample_pcm_audio

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from music_assistant_models.media_items.audio_format import AudioFormat

# How long the music takes to go down before the clip and to come back up after it.
DUCK_RAMP_S = 0.2


class AnnouncementOverlay:
    """
    One announcement clip, placed in the audio of a playback session.

    The session starts it at an offset in its audio and tells it which audio it sent, so
    the overlay knows the server-clock time its parts play at.
    """

    def __init__(
        self, clip: bytes, pcm_format: AudioFormat, volume_gains: Iterable[float] = ()
    ) -> None:
        """
        Initialize the overlay. The session starts it.

        The music under the clip is turned down further by the largest volume gain, so it
        keeps the duck level on that player and is quieter than that on the others: the
        announcement is clear on every player. A player that was silent has an infinite
        gain, which only counts when all of them were.

        :param clip: The announcement audio, as 32-bit float PCM.
        :param pcm_format: The format of the clip, which is that of the session audio.
        :param volume_gains: For each player that plays the announcement, the amplitude its
            volume change multiplies its audio by: 1.0 for a volume that stays as it is.
        """
        self.pcm_format = pcm_format
        # server-clock time the session may not start the overlay before
        self.not_before_us: int | None = None
        self.start_offset_us: int | None = None
        self._clip = _to_frames(clip, pcm_format)
        duck = 10 ** (ANNOUNCEMENT_DUCK_DB / 20)
        gains = list(volume_gains)
        # a player that was silent does not have the others lose their music
        volume_gain = max([gain for gain in gains if math.isfinite(gain)] or gains, default=1.0)
        # never louder than the music was
        self._music_gain = min(1.0, duck / volume_gain) if volume_gain > 0 else 1.0
        # Server-clock times of the start of the lead-in, the end of the clip and the end
        # of the overlay, each known once the audio that holds it was sent. None when the
        # session audio stopped before that.
        loop = asyncio.get_running_loop()
        self._started: asyncio.Future[int | None] = loop.create_future()
        self._clip_ended: asyncio.Future[int | None] = loop.create_future()
        self._ended: asyncio.Future[int | None] = loop.create_future()
        self._placed = asyncio.Event()
        self._cancelled = asyncio.Event()

    @property
    def pending(self) -> bool:
        """Return whether the session still has to place the overlay in its audio."""
        return not self._placed.is_set()

    @property
    def cancelled(self) -> bool:
        """Return whether the audio the overlay plays over stopped."""
        return self._cancelled.is_set()

    @property
    def duration_us(self) -> int:
        """Return the length of the overlay: lead-in, clip, tail and the music coming back."""
        return _to_us(self._total_frames, self.pcm_format.sample_rate)

    @property
    def clip_end_us(self) -> int:
        """Return where the announcement audio ends, counted from the start of the overlay."""
        return _to_us(self._lead_frames + len(self._clip), self.pcm_format.sample_rate)

    @property
    def end_offset_us(self) -> int | None:
        """Return where the overlay ends in the session audio, None until it started."""
        if self.start_offset_us is None:
            return None
        return self.start_offset_us + self.duration_us

    def start(self, offset_us: int) -> None:
        """
        Place the overlay in the session audio.

        :param offset_us: Where the lead-in starts in the session audio.
        """
        self.start_offset_us = offset_us
        self._placed.set()

    def mix(self, pcm: bytes, offset_us: int, pcm_format: AudioFormat) -> bytes:
        """
        Return a chunk of session audio with the overlay mixed in.

        :param pcm: The chunk, as 32-bit float PCM.
        :param offset_us: Where the chunk starts in the session audio.
        :param pcm_format: The format of the chunk: that of the clip, or the same with more
            channels, of which the first ones (the front pair) then play the clip.
        """
        if self.start_offset_us is None or (
            pcm_format != self.pcm_format and not _has_more_channels(pcm_format, self.pcm_format)
        ):
            return pcm
        frames = _to_frames(pcm, pcm_format)
        position = round((offset_us - self.start_offset_us) * pcm_format.sample_rate / 1_000_000)
        first = max(0, position)
        last = min(self._total_frames, position + len(frames))
        if first >= last:
            return pcm
        mixed = frames.copy()
        part = mixed[first - position : last - position]
        part *= self._music_gains(first, last)[:, np.newaxis]
        clip_first = max(first, self._lead_frames)
        clip_last = min(last, self._lead_frames + len(self._clip))
        if clip_first < clip_last:
            mixed[clip_first - position : clip_last - position, : self._clip.shape[1]] += (
                self._clip[clip_first - self._lead_frames : clip_last - self._lead_frames]
            )
        # only what was mixed: the audio around it keeps its headroom for the DSP
        np.clip(part, -1.0, 1.0, out=part)
        return mixed.tobytes()

    def on_committed(self, offset_us: int, start_us: int, duration_us: int) -> None:
        """
        Take note of session audio that was sent to the players.

        :param offset_us: Where the audio starts in the session audio.
        :param start_us: The server-clock time the audio plays at.
        :param duration_us: The length of the audio.
        """
        if (start_offset_us := self.start_offset_us) is None:
            return
        sent_until_us = offset_us + duration_us
        if not self._started.done() and offset_us <= start_offset_us < sent_until_us:
            self._started.set_result(start_us + start_offset_us - offset_us)
        for sent, part_end_us in (
            (self._clip_ended, start_offset_us + self.clip_end_us),
            (self._ended, start_offset_us + self.duration_us),
        ):
            if not sent.done() and offset_us < part_end_us <= sent_until_us:
                sent.set_result(start_us + part_end_us - offset_us)

    def fail(self, error: BaseException) -> None:
        """
        End an overlay that cannot be mixed in.

        :param error: Why the announcement cannot play.
        """
        self._placed.set()
        if not self._started.done():
            self._started.set_exception(error)
            # read by whoever waits for the start, and by nobody when none does
            self._started.exception()

    def cancel(self) -> None:
        """End the overlay: the audio it plays over stopped, or nobody plays it any more."""
        self._placed.set()
        self._cancelled.set()
        for sent in (self._started, self._clip_ended, self._ended):
            if not sent.done():
                sent.set_result(None)

    async def wait_placed(self) -> None:
        """Wait until the session placed the overlay in its audio, or could not."""
        await self._placed.wait()

    async def wait_started(self) -> int | None:
        """
        Wait until the audio the lead-in starts in was sent to the players.

        :return: The server-clock time the lead-in starts at, None when the overlay ended
            before that audio was sent.
        :raises NativeAnnouncementUnavailable: If the session could not mix the overlay in.
        """
        # shielded: a caller that is cancelled must not end the wait of the others
        return await asyncio.shield(self._started)

    async def wait_clip_ended(self) -> int | None:
        """
        Wait until the last audio of the announcement was sent to the players.

        :return: The server-clock time the announcement audio ends at, None when the
            overlay ended before that audio was sent.
        """
        return await asyncio.shield(self._clip_ended)

    async def wait_until(self, instant_us: int, now_us: Callable[[], int]) -> bool:
        """
        Wait for a server-clock time.

        :param instant_us: The server-clock time to wait for.
        :param now_us: Returns the current server-clock time.
        :return: False when the audio the overlay plays over stopped before that time.
        """
        while not self._cancelled.is_set() and (remaining_us := instant_us - now_us()) > 0:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._cancelled.wait(), remaining_us / 1_000_000)
        return not self._cancelled.is_set()

    async def wait_ended(self, now_us: Callable[[], int]) -> None:
        """
        Wait until the overlay played to its end, or the audio it plays over stopped.

        The end is that of the audio as it was sent: a source that stalls moves it.

        :param now_us: Returns the current server-clock time.
        """
        if (end_us := await asyncio.shield(self._ended)) is not None:
            await self.wait_until(end_us, now_us)

    async def convert(self, pcm_format: AudioFormat) -> None:
        """
        Follow the session to another audio format.

        :param pcm_format: The format the session audio continues in.
        """
        if pcm_format == self.pcm_format:
            return
        clip = b"".join(
            [
                chunk
                async for chunk in resample_pcm_audio(
                    self._clip.tobytes(), self.pcm_format, pcm_format
                )
            ]
        )
        self._clip = _to_frames(clip, pcm_format)
        self.pcm_format = pcm_format

    @property
    def _lead_frames(self) -> int:
        """Return the length of the ducked silence before the clip, in frames."""
        return int(self.pcm_format.sample_rate * ANNOUNCEMENT_DUCK_LEAD_S)

    @property
    def _ramp_frames(self) -> int:
        """Return how long the music takes to go down or come back up, in frames."""
        return int(self.pcm_format.sample_rate * DUCK_RAMP_S)

    @property
    def _total_frames(self) -> int:
        """Return the length of the overlay, in frames."""
        tail_frames = int(self.pcm_format.sample_rate * ANNOUNCEMENT_DUCK_TAIL_S)
        return self._lead_frames + len(self._clip) + tail_frames + self._ramp_frames

    def _music_gains(self, first: int, last: int) -> np.ndarray:
        """
        Return the gain of the music for a range of frames of the overlay.

        :param first: The first frame, counted from the start of the overlay.
        :param last: The frame after the last one.
        """
        ramp_frames = self._ramp_frames
        frames = np.arange(first, last, dtype=np.float64)
        # down over the first ramp, up again over the last one
        down = np.clip(frames / ramp_frames, 0.0, 1.0)
        up = np.clip((frames - (self._total_frames - ramp_frames)) / ramp_frames, 0.0, 1.0)
        return (1.0 - (1.0 - self._music_gain) * (down - up)).astype(np.float32)


def _has_more_channels(pcm_format: AudioFormat, clip_format: AudioFormat) -> bool:
    """
    Return whether a format is that of a clip with more channels.

    :param pcm_format: The format of a chunk.
    :param clip_format: The format of the clip.
    """
    return pcm_format.channels > clip_format.channels and (
        pcm_format.content_type,
        pcm_format.sample_rate,
        pcm_format.bit_depth,
    ) == (clip_format.content_type, clip_format.sample_rate, clip_format.bit_depth)


def _to_frames(pcm: bytes, pcm_format: AudioFormat) -> np.ndarray:
    """Return 32-bit float PCM as an array of frames, one row per frame."""
    frame_size = 4 * pcm_format.channels
    samples = np.frombuffer(pcm[: len(pcm) - len(pcm) % frame_size], dtype="<f4")
    return samples.reshape(-1, pcm_format.channels)


def _to_us(frames: int, sample_rate: int) -> int:
    """Return the duration of a number of frames in microseconds."""
    return frames * 1_000_000 // sample_rate
