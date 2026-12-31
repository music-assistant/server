"""
The crossfade of a Sendspin playback session that skips to another item of its queue.

The crossfade sits at a fixed place in the session audio, as an announcement does (see
announce_overlay.py): every chunk the session produces passes through it. From there the item
that played fades out over the start of the item the session skips to, which fades in.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import numpy as np

from music_assistant.helpers.audio import resample_pcm_audio

if TYPE_CHECKING:
    from music_assistant_models.media_items.audio_format import AudioFormat

# The longest the item that played takes to fade out.
SKIP_CROSSFADE_S = 0.3


class SkipCrossfade:
    """
    A crossfade from the item a session played into the item it skips to.

    The session starts it where it cut its audio for the skip, with the audio of the item
    that played from there on.
    """

    def __init__(self, pcm_format: AudioFormat) -> None:
        """
        Initialize the crossfade. The session starts it.

        :param pcm_format: The format of the session audio.
        """
        self.pcm_format = pcm_format
        self.start_offset_us: int | None = None
        self._tail = _to_frames(b"", pcm_format)
        self._placed = asyncio.Event()
        self._cancelled = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        """Return whether the audio the crossfade plays over stopped."""
        return self._cancelled.is_set()

    @property
    def end_offset_us(self) -> int | None:
        """Return where the item that played is faded out in the session audio, None until then."""
        if self.start_offset_us is None:
            return None
        return self.start_offset_us + len(self._tail) * 1_000_000 // self.pcm_format.sample_rate

    def start(self, offset_us: int, tail: bytes) -> None:
        """
        Place the crossfade in the session audio.

        :param offset_us: Where the crossfade starts in the session audio.
        :param tail: The audio of the item that played from there on, as 32-bit float PCM in
            the format of the session audio. It fades out over its whole length.
        """
        self._tail = _to_frames(tail, self.pcm_format)
        self.start_offset_us = offset_us
        self._placed.set()

    def mix(self, pcm: bytes, offset_us: int, pcm_format: AudioFormat) -> bytes:
        """
        Return a chunk of session audio with the item that played mixed in, fading out.

        :param pcm: The chunk, as 32-bit float PCM.
        :param offset_us: Where the chunk starts in the session audio.
        :param pcm_format: The format of the chunk.
        """
        if self.start_offset_us is None or pcm_format != self.pcm_format:
            return pcm
        tail = self._tail
        frames = _to_frames(pcm, pcm_format)
        position = round((offset_us - self.start_offset_us) * pcm_format.sample_rate / 1_000_000)
        first = max(0, position)
        last = min(len(tail), position + len(frames))
        if first >= last:
            return pcm
        # a cosine from the full level down to silence, and its complement for the new item, so
        # the two add up to the full level all along
        fade_out = (0.5 + 0.5 * np.cos(np.pi * np.arange(first, last) / len(tail))).astype(
            np.float32
        )[:, np.newaxis]
        mixed = frames.copy()
        part = mixed[first - position : last - position]
        part *= 1.0 - fade_out
        part += tail[first:last] * fade_out
        return mixed.tobytes()

    def on_committed(self, offset_us: int, start_us: int, duration_us: int) -> None:
        """
        Take note of session audio that was sent to the players, which the crossfade needs not.

        :param offset_us: Where the audio starts in the session audio.
        :param start_us: The server-clock time the audio plays at.
        :param duration_us: The length of the audio.
        """

    def cancel(self) -> None:
        """End the crossfade: the audio it plays over stopped, or it is not needed any more."""
        self._placed.set()
        self._cancelled.set()

    async def wait_placed(self) -> None:
        """Wait until the session placed the crossfade in its audio, or could not."""
        await self._placed.wait()

    async def convert(self, pcm_format: AudioFormat) -> None:
        """
        Follow the session to another audio format.

        :param pcm_format: The format the session audio continues in.
        """
        if pcm_format == self.pcm_format:
            return
        tail = b"".join(
            [
                chunk
                async for chunk in resample_pcm_audio(
                    self._tail.tobytes(), self.pcm_format, pcm_format
                )
            ]
        )
        self._tail = _to_frames(tail, pcm_format)
        self.pcm_format = pcm_format


def _to_frames(pcm: bytes, pcm_format: AudioFormat) -> np.ndarray:
    """Return 32-bit float PCM as an array of frames, one row per frame."""
    frame_size = 4 * pcm_format.channels
    samples = np.frombuffer(pcm[: len(pcm) - len(pcm) % frame_size], dtype="<f4")
    return samples.reshape(-1, pcm_format.channels)
