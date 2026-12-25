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
    audio_buffer: AudioBuffer,
    lead_in: FilterLeadIn | None,
    seek_position_ms: int = 0,
    start_on_lead_in: bool = True,
    gain: float | None = None,
    gain_stage: bool = False,
) -> np.ndarray[Any, Any]:
    """
    Return what a read gives through the filter with a memory.

    :param audio_buffer: The buffer to read.
    :param lead_in: The lead-in of the read.
    :param seek_position_ms: Where the read starts.
    :param start_on_lead_in: Whether the read starts its filters on its lead-in.
    :param gain: A gain in dB for the audio of the read.
    :param gain_stage: Whether a gain stage gives that gain, in place of a filter.
    """
    filters = [MEMORY]
    if gain is not None and not gain_stage:
        filters.insert(0, f"volume={gain}dB")
    stream = audio_buffer.get_stream(
        FLOAT_MONO,
        seek_position_ms=seek_position_ms,
        filter_params=filters,
        exact_seek=True,
        gain_stage=(
            GainStage(ItemGain(gain), audio_buffer.pcm_format)
            if gain is not None and gain_stage
            else None
        ),
        lead_in=lead_in,
        start_on_lead_in=start_on_lead_in,
        filter_gain=gain if gain is not None and not gain_stage else 0.0,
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


@pytest.mark.parametrize("seek_position_ms", [0, 500])
async def test_a_read_that_does_not_start_on_its_lead_in_leaves_its_end(
    seek_position_ms: int,
) -> None:
    """
    A read that starts its filters on nothing leaves its end to the read after it.

    Neither the end of the read before it nor the audio ahead of its position is its start.
    """
    samples = _noise(4)
    cut, start = 2 * RATE + 321, seek_position_ms * RATE // 1000
    first, second = await _buffer(samples[:cut]), await _buffer(samples[cut:])
    in_one_go = await _filtered(await _buffer(samples[start:]), None)
    lead_in = FilterLeadIn(_lead_in_frames)
    await _filtered(await _buffer(_noise(2, seed=2)), lead_in)

    read = np.concatenate(
        [
            await _filtered(first, lead_in, seek_position_ms, start_on_lead_in=False),
            await _filtered(second, lead_in),
        ]
    )

    np.testing.assert_allclose(read, in_one_go, atol=1e-5)


@pytest.mark.parametrize("gains", [(-6.6, -0.3), (-0.3, -6.6), (None, 3.0), (-4.0, None)])
@pytest.mark.parametrize("second_stage", [False, True])
@pytest.mark.parametrize("first_stage", [False, True])
async def test_the_end_of_a_read_starts_the_next_one_at_the_gain_it_played_at(
    first_stage: bool, second_stage: bool, gains: tuple[float | None, float | None]
) -> None:
    """Two items at gains of their own are read as their gained audio in one read."""
    await GainStage.load()
    samples = _noise(4)
    cut = 2 * RATE + 321
    factors = [10 ** ((gain or 0.0) / 20) for gain in gains]
    gained = np.concatenate([samples[:cut] * factors[0], samples[cut:] * factors[1]])
    in_one_go = await _filtered(await _buffer(gained.astype("<f4")), None)
    lead_in = FilterLeadIn(_lead_in_frames)

    read = np.concatenate(
        [
            await _filtered(
                await _buffer(samples[:cut]), lead_in, gain=gains[0], gain_stage=first_stage
            ),
            await _filtered(
                await _buffer(samples[cut:]), lead_in, gain=gains[1], gain_stage=second_stage
            ),
        ]
    )

    np.testing.assert_allclose(read, in_one_go, atol=1e-5)


async def test_a_short_read_at_another_gain_leaves_an_end_of_its_own_audio() -> None:
    """An end has one gain: the start of a short item at another gain is no part of its end."""
    samples = _noise(3)
    lead_in = FilterLeadIn(_lead_in_frames)
    await _filtered(await _buffer(samples[: 2 * RATE]), lead_in, gain=-6.0)

    await _filtered(await _buffer(samples[2 * RATE : 2 * RATE + 100]), lead_in, gain=-1.0)

    assert lead_in.take_end(FLOAT_MONO) == (samples[2 * RATE : 2 * RATE + 100].tobytes(), -1.0)


async def test_the_end_of_a_read_is_counted_from_a_start_at_another_gain() -> None:
    """The filters of a read got its start, so its end is counted from there at any gain."""
    samples = _noise(4)
    cut = 2 * RATE + 321
    lead_in = FilterLeadIn(_lead_in_frames)
    await _filtered(await _buffer(samples[:cut]), lead_in, gain=-6.0)

    await _filtered(await _buffer(samples[cut:]), lead_in, gain=-1.0)

    given = _lead_in_frames(cut) + len(samples) - cut
    assert _lead_in_frames(given) != _lead_in_frames(len(samples) - cut)
    end, gain = lead_in.take_end(FLOAT_MONO)
    assert (end, gain) == (samples[-_lead_in_frames(given) :].tobytes(), -1.0)


@pytest.mark.parametrize(
    ("read", "asked"),
    [
        ({}, True),
        ({"pcm_format": INTEGER_MONO}, False),
        ({"start_on_lead_in": False}, False),
        ({"seek_position_ms": 500}, False),
        ({"filter_params": None}, False),
        (None, False),
    ],
)
async def test_a_held_end_is_the_start_of_a_read_that_asked_for_one(
    read: dict[str, Any] | None, asked: bool
) -> None:
    """Only a read that would have started on the end held elsewhere asked for it."""
    held = FilterLeadIn(_lead_in_frames)
    await _filtered(await _buffer(_noise(2, seed=2)), held)
    ahead = FilterLeadIn(_lead_in_frames)
    if read is not None:
        pcm_format = read.pop("pcm_format", FLOAT_MONO)
        samples = _noise(2) if pcm_format == FLOAT_MONO else np.zeros(RATE, "<i2")
        stream = (await _buffer(samples, pcm_format)).get_stream(
            FLOAT_MONO, **{"filter_params": [MEMORY], "exact_seek": True, **read}, lead_in=ahead
        )
        async with aclosing(stream):
            await anext(stream)

    assert held.holds_start_of(ahead) is asked
    assert held.holds_end


@pytest.mark.parametrize("short_reads", [(100, 0), (100, 300, 50)])
async def test_short_and_empty_reads_pass_the_end_on(short_reads: tuple[int, ...]) -> None:
    """Items shorter than the lead-in, and one without audio, sit between two items unheard."""
    samples = _noise(4)
    whole = await _filtered(await _buffer(samples), None)
    cuts = [0, *(2 * RATE + sum(short_reads[:count]) for count in range(len(short_reads) + 1))]
    cuts.append(len(samples))
    lead_in = FilterLeadIn(_lead_in_frames)

    parts = [
        await _filtered(await _buffer(samples[start:end]), lead_in) for start, end in pairwise(cuts)
    ]

    assert [len(part) for part in parts[1:-1]] == list(short_reads)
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
