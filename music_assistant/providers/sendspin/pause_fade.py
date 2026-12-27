"""
The fade to silence of a Sendspin playback session that pauses, or skips to another item.

The fade sits at a fixed place in the session audio, as an announcement does (see
announce_overlay.py): every chunk the session produces passes through it. The audio goes
down to silence from there, and stays silent until the session stops.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.media_items.audio_format import AudioFormat

# How long the audio takes to go down to silence, on a pause and on a skip to another item.
PAUSE_FADE_S = 1.0
SKIP_FADE_S = 0.3


class PauseFade:
    """
    A fade to silence, placed in the audio of a playback session.

    The session starts it at an offset in its audio and tells it which audio it sent, so
    the fade knows the server-clock time it ends at.
    """

    def __init__(
        self, pcm_format: AudioFormat, fade_s: float = PAUSE_FADE_S, silence_s: float = 0.0
    ) -> None:
        """
        Initialize the fade. The session starts it.

        :param pcm_format: The format of the session audio.
        :param fade_s: How long the audio takes to go down to silence.
        :param silence_s: How long the silence lasts that the fade ends with.
        """
        self.pcm_format = pcm_format
        self.fade_s = fade_s
        self.silence_s = silence_s
        # the fade starts at the first audio the players can take, without a time to wait for
        self.not_before_us: int | None = None
        self.start_offset_us: int | None = None
        # server-clock time the fade ends at, known once the audio that holds it was sent;
        # None when the session audio stopped before that
        self._ended: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()
        self._placed = asyncio.Event()
        self._cancelled = asyncio.Event()

    @property
    def pending(self) -> bool:
        """Return whether the session still has to place the fade in its audio."""
        return not self._placed.is_set()

    @property
    def cancelled(self) -> bool:
        """Return whether the audio the fade plays over stopped."""
        return self._cancelled.is_set()

    @property
    def end_offset_us(self) -> int | None:
        """Return where the fade ends in the session audio, None until it started."""
        if self.start_offset_us is None:
            return None
        return self.start_offset_us + int((self.fade_s + self.silence_s) * 1_000_000)

    def start(self, offset_us: int) -> None:
        """
        Place the fade in the session audio.

        :param offset_us: Where the fade starts in the session audio.
        """
        self.start_offset_us = offset_us
        self._placed.set()

    def mix(self, pcm: bytes, offset_us: int, pcm_format: AudioFormat) -> bytes:
        """
        Return a chunk of session audio with the fade applied.

        :param pcm: The chunk, as 32-bit float PCM.
        :param offset_us: Where the chunk starts in the session audio.
        :param pcm_format: The format of the chunk, with any number of channels.
        """
        if (start_offset_us := self.start_offset_us) is None:
            return pcm
        fade_frames = int(pcm_format.sample_rate * self.fade_s)
        position = round((offset_us - start_offset_us) * pcm_format.sample_rate / 1_000_000)
        if position >= fade_frames:
            return bytes(len(pcm))
        frames = np.frombuffer(pcm, dtype="<f4").reshape(-1, pcm_format.channels)
        if position + len(frames) <= 0:
            return pcm
        # a cosine from the full level down to silence, which it stays at after the fade
        progress = np.clip(np.arange(position, position + len(frames)), 0, fade_frames)
        gains = (0.5 + 0.5 * np.cos(np.pi * progress / fade_frames)).astype(np.float32)
        return (frames * gains[:, np.newaxis]).tobytes()

    def on_committed(self, offset_us: int, start_us: int, duration_us: int) -> None:
        """
        Take note of session audio that was sent to the players.

        :param offset_us: Where the audio starts in the session audio.
        :param start_us: The server-clock time the audio plays at.
        :param duration_us: The length of the audio.
        """
        end_offset_us = self.end_offset_us
        if (
            end_offset_us is not None
            and not self._ended.done()
            and end_offset_us <= offset_us + duration_us
        ):
            self._ended.set_result(start_us + end_offset_us - offset_us)

    def fail(self, error: BaseException) -> None:
        """
        End a fade the session cannot place in its audio.

        :param error: Why the fade cannot be placed.
        """
        self.cancel()

    def cancel(self) -> None:
        """End the fade: the audio it plays over stopped, or the fade is not needed any more."""
        self._placed.set()
        self._cancelled.set()
        if not self._ended.done():
            self._ended.set_result(None)

    async def wait_placed(self) -> None:
        """Wait until the session placed the fade in its audio, or could not."""
        await self._placed.wait()

    async def wait_sent(self) -> int | None:
        """
        Wait until the audio up to the end of the fade was sent to the players.

        :return: The server-clock time the fade ends at, None when the audio it plays over
            stopped before that.
        """
        return await asyncio.shield(self._ended)

    async def wait_ended(self, now_us: Callable[[], int]) -> None:
        """
        Wait until the fade played to its end, or the audio it plays over stopped.

        The end is that of the audio as it was sent: a source that stalls moves it.

        :param now_us: Returns the current server-clock time.
        """
        if (end_us := await self.wait_sent()) is None:
            return
        while not self._cancelled.is_set() and (remaining_us := end_us - now_us()) > 0:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._cancelled.wait(), remaining_us / 1_000_000)

    async def convert(self, pcm_format: AudioFormat) -> None:
        """
        Follow the session to another audio format.

        :param pcm_format: The format the session audio continues in.
        """
        self.pcm_format = pcm_format
