"""Tests for the lead-in of a read of an AudioBuffer: the audio its filters start on."""

from __future__ import annotations

from contextlib import aclosing
from itertools import pairwise
from typing import Any

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.audio_buffer import AudioBuffer, FilterLeadIn
from music_assistant.controllers.streams.constants import BufferMode
from music_assistant.controllers.streams.item_gain import GainStage, ItemGain

RATE = 8000
FLOAT_MONO = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=1
)
INTEGER_MONO = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=RATE, bit_depth=16, channels=1
)
# a filter with a memory: it only gives the audio of a longer read when it starts on that audio
MEMORY = "lowpass=f=100:p=2"
# what this filter needs: a tenth of a second, from the start of a block of 64 frames
LEAD_IN_FRAMES, BLOCK = 800, 64


def _lead_in_frames(frames_ahead: int) -> int:
    """Return the lead-in the filter of these tests needs."""
    return min(frames_ahead, frames_ahead % BLOCK + LEAD_IN_FRAMES)


def _noise(seconds: float, seed: int = 1) -> np.ndarray[Any, Any]:
    """Return audio in which no part is like another."""
    samples: np.ndarray[Any, Any] = np.random.default_rng(seed).uniform(
        -0.5, 0.5, int(seconds * RATE)
    )
    return samples.astype("<f4")


async def _buffer(
    samples: np.ndarray[Any, Any],
    pcm_format: AudioFormat = FLOAT_MONO,
    mode: BufferMode = BufferMode.SEEKABLE,
) -> AudioBuffer:
    """Return a buffer that holds samples, in chunks of a second."""
    audio_buffer = AudioBuffer(pcm_format, mode=mode)
    pcm = samples.tobytes()
    for start in range(0, len(pcm), pcm_format.pcm_sample_size):
        await audio_buffer._put(pcm[start : start + pcm_format.pcm_sample_size])
    await audio_buffer._set_eof()
    return audio_buffer


async def _raw(audio_buffer: AudioBuffer, **read: Any) -> np.ndarray[Any, Any]:
    """Return what a raw read of a float buffer gives."""
    pcm = b"".join([chunk async for chunk in audio_buffer.get_raw_stream(**read)])
    return np.frombuffer(pcm, "<f4")


async def _filtered(
    audio_buffer: AudioBuffer, lead_in: FilterLeadIn | None, seek_position_ms: int = 0
) -> np.ndarray[Any, Any]:
    """Return what a read gives through the filter with a memory."""
    stream = audio_buffer.get_stream(
        FLOAT_MONO,
        seek_position_ms=seek_position_ms,
        filter_params=[MEMORY],
        exact_seek=True,
        lead_in=lead_in,
    )
    return np.frombuffer(b"".join([chunk async for chunk in stream]), "<f4")


@pytest.mark.parametrize("seek_position_ms", [1500, 2000, 2010])
async def test_a_raw_read_starts_its_lead_in_ahead_of_the_position(seek_position_ms: int) -> None:
    """The frames ahead of the position come first: of its own second, and of the one before."""
    samples = _noise(3)
    audio_buffer = await _buffer(samples)

    read = await _raw(
        audio_buffer, seek_position_ms=seek_position_ms, exact_seek=True, lead_in_frames=100
    )

    start = seek_position_ms * RATE // 1000
    np.testing.assert_array_equal(read, samples[start - 100 :])


async def test_a_raw_read_gets_silence_for_what_the_buffer_does_not_hold() -> None:
    """A lead-in is as long as asked: silence stands in for audio that is gone, or never was."""
    samples = _noise(3)
    audio_buffer = await _buffer(samples)
    audio_buffer._chunks.popleft()
    audio_buffer._discarded_chunks += 1

    read = await _raw(audio_buffer, seek_position_ms=1010, exact_seek=True, lead_in_frames=100)

    assert not read[:20].any()
    np.testing.assert_array_equal(read[20:], samples[RATE:])

    rolling = await _buffer(samples, mode=BufferMode.ROLLING)
    read = await _raw(rolling, lead_in_frames=100)
    assert not read[:100].any()
    np.testing.assert_array_equal(read[100:], samples)


async def test_a_raw_read_without_a_lead_in_is_the_audio_from_the_position() -> None:
    """Nothing comes ahead of a read that asks for no lead-in."""
    samples = _noise(3)
    audio_buffer = await _buffer(samples)

    read = await _raw(audio_buffer, seek_position_ms=1500, exact_seek=True)

    np.testing.assert_array_equal(read, samples[RATE * 3 // 2 :])


async def test_the_lead_in_of_a_raw_read_has_the_gain_of_the_item() -> None:
    """The gain stage applies to the second before the position as to the audio after it."""
    integers = np.round(_noise(3) * 2**15).astype("<i2")
    audio_buffer = await _buffer(integers, INTEGER_MONO)
    await GainStage.load()
    gain_stage = GainStage(ItemGain(-6.0), INTEGER_MONO)

    read = await _raw(
        audio_buffer,
        seek_position_ms=2000,
        exact_seek=True,
        gain_stage=gain_stage,
        lead_in_frames=100,
    )

    expected = integers[2 * RATE - 100 :] / 2**15 * 10 ** (-6 / 20)
    np.testing.assert_allclose(read, expected, atol=1e-6)


@pytest.mark.parametrize("seek_position_ms", [50, 1000, 1500, 2345])
async def test_a_read_inside_an_item_goes_on_as_the_read_from_its_start(
    seek_position_ms: int,
) -> None:
    """Filters that start on the audio ahead of the position give the audio of one long read."""
    audio_buffer = await _buffer(_noise(4))
    whole = await _filtered(audio_buffer, None)

    read = await _filtered(audio_buffer, FilterLeadIn(_lead_in_frames), seek_position_ms)

    start = seek_position_ms * RATE // 1000
    assert len(read) == len(whole) - start
    np.testing.assert_allclose(read, whole[start:], atol=1e-5)
    # which the filter does not give without its lead-in
    cold = await _filtered(audio_buffer, None, seek_position_ms)
    assert np.abs(cold - whole[start:]).max() > 0.01


async def test_a_read_at_the_start_of_an_item_starts_on_the_end_of_the_read_before() -> None:
    """Two items read one after the other with one lead-in give the audio of both in one read."""
    samples = _noise(4)
    whole = await _filtered(await _buffer(samples), None)
    first, second = (
        await _buffer(samples[: 2 * RATE + 321]),
        await _buffer(samples[2 * RATE + 321 :]),
    )
    lead_in = FilterLeadIn(_lead_in_frames)

    read = np.concatenate([await _filtered(first, lead_in), await _filtered(second, lead_in)])

    np.testing.assert_allclose(read, whole, atol=1e-5)
    assert lead_in.holds_end


async def test_a_short_and_an_empty_read_pass_the_end_on() -> None:
    """An item shorter than the lead-in, and one without audio, sit between two items unheard."""
    samples = _noise(4)
    whole = await _filtered(await _buffer(samples), None)
    cuts = [0, 2 * RATE, 2 * RATE + 100, 2 * RATE + 100, len(samples)]
    lead_in = FilterLeadIn(_lead_in_frames)

    parts = [
        await _filtered(await _buffer(samples[start:end]), lead_in) for start, end in pairwise(cuts)
    ]

    assert [len(part) for part in parts] == [2 * RATE, 100, 0, 2 * RATE - 100]
    np.testing.assert_allclose(np.concatenate(parts), whole, atol=1e-5)


async def test_a_read_does_not_start_on_an_end_that_was_cleared() -> None:
    """The item starts as the first one where the stream forgot the end."""
    samples = _noise(2)
    cold = await _filtered(await _buffer(samples), None)
    lead_in = FilterLeadIn(_lead_in_frames)
    await _filtered(await _buffer(_noise(2, seed=2)), lead_in)

    lead_in.clear()

    np.testing.assert_array_equal(await _filtered(await _buffer(samples), lead_in), cold)


async def test_a_read_does_not_start_on_an_end_in_another_format() -> None:
    """The item starts as the first one where it cannot use the end of the one before."""
    samples = _noise(2)
    cold = await _filtered(await _buffer(samples), None)
    lead_in = FilterLeadIn(_lead_in_frames)
    integers = np.round(_noise(2, seed=2) * 2**15).astype("<i2")

    await _filtered(await _buffer(integers, INTEGER_MONO), lead_in)

    assert lead_in.holds_end
    np.testing.assert_array_equal(await _filtered(await _buffer(samples), lead_in), cold)


async def test_a_read_that_is_left_early_leaves_no_end() -> None:
    """Only a read that gave all of its audio has an end to start the next one on."""
    audio_buffer = await _buffer(_noise(30))
    lead_in = FilterLeadIn(_lead_in_frames)
    await _filtered(await _buffer(_noise(2, seed=2)), lead_in)

    stream = audio_buffer.get_stream(FLOAT_MONO, filter_params=[MEMORY], lead_in=lead_in)
    async with aclosing(stream):
        await anext(stream)

    assert not lead_in.holds_end


async def test_a_read_without_filters_takes_no_lead_in() -> None:
    """Audio that passes no filter comes as it is, with nothing ahead of it."""
    samples = _noise(3)
    audio_buffer = await _buffer(samples)
    lead_in = FilterLeadIn(_lead_in_frames)

    stream = audio_buffer.get_stream(
        FLOAT_MONO, seek_position_ms=1500, exact_seek=True, lead_in=lead_in
    )
    read = np.frombuffer(b"".join([chunk async for chunk in stream]), "<f4")

    np.testing.assert_array_equal(read, samples[RATE * 3 // 2 :])
    assert not lead_in.holds_end
