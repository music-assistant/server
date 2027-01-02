"""
The volume normalization gain of an item played with Automatic normalization.

An item without a loudness value of its own starts at one gain, chosen from the best estimate
before its first sample. It may get one slow correction while it plays, on audio that no
reader has had yet; the tracks of an album share one estimated gain, which each limits by its
own channel count, and get no corrections. The gain is a function of the position in the item,
so every stream of the item (a seek, a resume, a second reader, the fade into it and its own
audio after the fade) gets the same gain at the same position. The gain lives as long as the
stream details of the item.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING

from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.constants import (
    NORMALIZATION_CORRECTION_MIN_DB,
    NORMALIZATION_CORRECTION_MUSIC_SECONDS,
    NORMALIZATION_CORRECTION_RATE_DB,
    NORMALIZATION_CORRECTION_SPOKEN_SECONDS,
)
from music_assistant.helpers.audio import PCM_FULL_SCALE, pcm_to_float

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.streamdetails import StreamDetails


@dataclass(frozen=True)
class GainCorrection:
    """The one change of the gain of an item while it plays."""

    # position in seconds where the gain starts to move
    start: float
    # gain in dB it moves to, at NORMALIZATION_CORRECTION_RATE_DB per second
    gain: float


class ItemGain:
    """The volume normalization gain of an item, as a function of the position in it."""

    def __init__(
        self,
        start_gain: float,
        target_loudness: float | None = None,
        estimate: float | None = None,
    ) -> None:
        """
        Initialize the gain of an item.

        :param start_gain: Gain in dB from the first sample of the item.
        :param target_loudness: The target loudness in LUFS the gain was chosen for.
        :param estimate: Gain in dB that the loudness estimated for the item, or for the album it
            plays as part of, asks for. None when it starts at the fixed gain.
        """
        self.start_gain = start_gain
        self.target_loudness = target_loudness
        self.estimate = estimate
        self.correction: GainCorrection | None = None
        # the one correction is installed
        self.corrected = False
        # the furthest whole second of the item a reader has been given
        self._furthest = -1
        # the rolling buffer positions are counted in, for an item that has no seekable positions
        self._rolling_buffer: weakref.ReferenceType[object] | None = None

    @property
    def loudness(self) -> float | None:
        """Return the loudness in LUFS the item is taken to have, None while nobody knows."""
        gain = self.estimate
        if self.corrected:
            gain = self.correction.gain if self.correction else self.start_gain
        if gain is None or self.target_loudness is None:
            return None
        return self.target_loudness - gain

    def gain_at(self, position: float) -> float:
        """
        Return the gain in dB at a position in the item.

        :param position: Seconds from the start of the item.
        """
        if (correction := self.correction) is None or position <= correction.start:
            return self.start_gain
        moved = (position - correction.start) * NORMALIZATION_CORRECTION_RATE_DB
        if correction.gain > self.start_gain:
            return min(self.start_gain + moved, correction.gain)
        return max(self.start_gain - moved, correction.gain)

    def correct(self, gain: float) -> bool:
        """
        Move the gain to the given gain, from the first second no reader has had yet.

        The item gets one correction at most: once one is installed, later calls do nothing.

        :param gain: Gain in dB to move to.
        :returns: Whether this call installed the correction; a gain that would change nothing
            installs none.
        """
        if self.corrected:
            return False
        if round(gain, 2) == self.start_gain:
            return False
        self.corrected = True
        self.correction = GainCorrection(start=float(self._furthest + 1), gain=round(gain, 2))
        return True

    def follow_rolling_buffer(self, buffer: object) -> None:
        """
        Count positions in a rolling buffer, which counts from its own start.

        A new rolling buffer plays on at the gain the item reached, from its own start, and a
        correction that is still under way goes on from there to its gain.

        :param buffer: The rolling buffer a reader of the item reads.
        """
        if self._rolling_buffer is not None and self._rolling_buffer() is not buffer:
            if (correction := self.correction) is not None:
                # the gain at the end of the last second a reader had
                self.start_gain = round(self.gain_at(self._furthest + 1), 2)
                self.correction = (
                    None
                    if self.start_gain == correction.gain
                    else GainCorrection(start=0.0, gain=correction.gain)
                )
            self._furthest = -1
        self._rolling_buffer = weakref.ref(buffer)

    def mark_served(self, position: int) -> None:
        """
        Note that a reader has been given the second at a position.

        :param position: The position in the item, in whole seconds.
        """
        self._furthest = max(self._furthest, position)


class GainStage:
    """Applies the gain of an item to the PCM chunks a reader of its buffer gets."""

    def __init__(
        self,
        item_gain: ItemGain,
        pcm_format: AudioFormat,
        before_chunk: Callable[[], None] | None = None,
        level_offset: float = 0.0,
    ) -> None:
        """
        Initialize the stage.

        :param item_gain: The gain of the item.
        :param pcm_format: The PCM format of the buffer, one of supports().
        :param before_chunk: Called before the gain of each chunk is taken, so the gain can be
            corrected on the audio that follows.
        :param level_offset: Gain in dB this stream plays at on top of the gain of the item.
        """
        self._gain = item_gain
        self._level_offset = level_offset
        self._pcm_format = pcm_format
        self._before_chunk = before_chunk
        self.output_format = AudioFormat(
            content_type=ContentType.PCM_F32LE,
            codec_type=ContentType.PCM_F32LE,
            sample_rate=pcm_format.sample_rate,
            bit_depth=32,
            channels=pcm_format.channels,
        )

    @staticmethod
    def supports(pcm_format: AudioFormat) -> bool:
        """
        Return whether the stage reads PCM in the given format.

        :param pcm_format: The PCM format of a buffer.
        """
        return pcm_format.content_type in PCM_FULL_SCALE

    @staticmethod
    async def load() -> None:
        """Load what the stage needs, off the event loop; await it before the first apply()."""
        if "numpy" not in sys.modules:
            await asyncio.to_thread(importlib.import_module, "numpy")

    def apply(self, position: int, chunk: bytes) -> bytes:
        """
        Return a chunk of the buffer with the gain applied, as 32-bit float PCM.

        :param position: The position of the chunk in the item, in whole seconds. A chunk holds
            a second of audio, or less at the end of the item.
        :param chunk: The PCM of the chunk, in the format of the buffer.
        """
        if self._before_chunk is not None:
            self._before_chunk()
        gain = self._gain
        gain.mark_served(position)
        # numpy is imported here to keep it off the server startup path
        import numpy as np  # noqa: PLC0415

        samples = pcm_to_float(chunk, self._pcm_format.content_type)
        channels = self._pcm_format.channels
        frames = samples.size // channels
        start_gain = gain.gain_at(position) + self._level_offset
        end_gain = (
            gain.gain_at(position + frames / self._pcm_format.sample_rate) + self._level_offset
        )
        if start_gain == end_gain:
            samples *= np.float32(10 ** (start_gain / 20))
        else:
            # a ramp, linear in dB, sample by sample
            ramp = np.linspace(start_gain, end_gain, frames, endpoint=False, dtype=np.float32)
            factors = np.power(np.float32(10), ramp / np.float32(20))
            samples = (samples.reshape(frames, channels) * factors[:, None]).reshape(-1)
        result: bytes = samples.astype("<f4", copy=False).tobytes()
        return result


class ItemGains:
    """The gains of the items that play, each kept as long as the stream details of its item."""

    def __init__(self) -> None:
        """Initialize the registry."""
        # by the id of the stream details; an entry leaves with its stream details
        self._gains: dict[int, ItemGain] = {}

    def get(self, streamdetails: StreamDetails) -> ItemGain | None:
        """
        Return the gain of an item, or None when it has none yet.

        :param streamdetails: The stream details of the item.
        """
        return self._gains.get(id(streamdetails))

    def get_or_create(
        self, streamdetails: StreamDetails, start_gain: float, estimate: float | None = None
    ) -> ItemGain:
        """
        Return the gain of an item, giving it one that starts at the given gain when it has none.

        :param streamdetails: The stream details of the item.
        :param start_gain: Gain in dB the item plays at from its first sample, if it has no gain.
        :param estimate: Gain in dB that the loudness estimated for the item, or for the album it
            plays as part of, asks for, if that start gain follows from one.
        """
        key = id(streamdetails)
        if (gain := self._gains.get(key)) is None:
            gain = self._gains[key] = ItemGain(start_gain, streamdetails.target_loudness, estimate)
            weakref.finalize(streamdetails, self._gains.pop, key, None)
        return gain


def corrected_gain(
    item_gain: ItemGain,
    target_loudness: float,
    measured: float | None,
    running: tuple[float, float] | None,
    spoken: bool,
) -> float | None:
    """
    Return the gain the item should move to, or None while it should keep its gain.

    :param item_gain: The gain of the item.
    :param target_loudness: The target loudness in LUFS.
    :param measured: The loudness of the whole item in LUFS, once measured.
    :param running: The loudness in LUFS of the audio measured so far and its length in seconds.
    :param spoken: Whether the item is a station, a podcast episode or an audiobook, whose
        running measurement is reliable early on and may correct the gain either way.
    """
    if measured is not None:
        return target_loudness - measured
    if running is None:
        return None
    loudness, seconds = running
    # what the start gain assumed the loudness of the item to be
    off = loudness - (target_loudness - item_gain.start_gain)
    if spoken:
        if seconds >= NORMALIZATION_CORRECTION_SPOKEN_SECONDS and (
            abs(off) > NORMALIZATION_CORRECTION_MIN_DB
        ):
            return target_loudness - loudness
    elif (
        seconds >= NORMALIZATION_CORRECTION_MUSIC_SECONDS and off > NORMALIZATION_CORRECTION_MIN_DB
    ):
        return target_loudness - loudness
    return None
