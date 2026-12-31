"""Tests for the channel count an audio buffer holds, and for when one is not reused."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.audio_buffer import AudioBuffer, _new_buffer
from music_assistant.controllers.streams.constants import (
    BUFFER_SIZE_MAP,
    DSD_BUFFER_MAX_BYTES,
    BufferSize,
)
from tests.controllers.streams.test_audio_buffer import (
    _make_mass_for_get_buffer,
    _make_stream_details,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.streamdetails import StreamDetails


def _details(channels: int, duration: int = 600) -> StreamDetails:
    """Return the stream details of a 16 bit PCM track with the given channel count."""
    details = _make_stream_details(
        MediaType.TRACK, duration=duration, allow_seek=True, queue_id="queue_a"
    )
    details.audio_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16, channels=channels
    )
    return details


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "expected"),
    [
        (1, 2, 1),
        (2, 2, 2),
        (4, 2, 2),
        (6, 2, 2),
        (8, 2, 2),
        (1, 6, 1),
        (2, 6, 2),
        (4, 6, 6),
        (6, 6, 6),
        (8, 6, 6),
        (1, 8, 1),
        (2, 8, 2),
        (4, 8, 6),
        (6, 8, 6),
        (8, 8, 8),
    ],
)
async def test_a_buffer_holds_its_source_in_the_nearest_width(
    source_channels: int, stream_channels: int, expected: int
) -> None:
    """A buffer holds the channels of its source, in no more of them than its stream has."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()

    buffer, _seek = _new_buffer(
        mass, _details(source_channels), 0, "test", stream_channels=lambda: stream_channels
    )

    try:
        assert buffer.pcm_format.channels == expected
        assert buffer.is_valid()
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


@pytest.mark.parametrize("source_channels", [1, 2, 6, 8])
async def test_a_buffer_for_no_stream_in_particular_is_stereo(source_channels: int) -> None:
    """Without a stream to play in, a buffer holds what it held: mono or stereo."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()

    buffer, _seek = _new_buffer(mass, _details(source_channels), 0, "test")

    try:
        assert buffer.pcm_format.channels == min(source_channels, 2)
        assert buffer.wanted_channels is None
        assert buffer.is_valid()
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "analyzed"),
    [
        (1, 8, True),
        (2, 6, True),
        (4, 2, True),
        (6, 2, True),
        (8, 2, True),
        (6, 6, True),
        (6, 8, True),
        (8, 8, True),
        (4, 6, False),
        (4, 8, False),
        (7, 8, False),
        (8, 6, False),
    ],
)
async def test_a_buffer_is_analyzed_when_its_stereo_mix_is_that_of_the_source(
    source_channels: int, stream_channels: int, analyzed: bool
) -> None:
    """A buffer that holds its source in another layout of several channels is not analyzed."""
    mass, start_analysis, scheduled_tasks = _make_mass_for_get_buffer()

    buffer, _seek = _new_buffer(
        mass, _details(source_channels), 0, "test", stream_channels=lambda: stream_channels
    )

    try:
        await asyncio.gather(*scheduled_tasks)
        assert start_analysis.await_count == int(analyzed)
    finally:
        await buffer.clear()


@pytest.mark.parametrize("preset", list(BufferSize))
@pytest.mark.parametrize("channels", [6, 8])
async def test_a_wide_buffer_is_bounded_by_bytes(channels: int, preset: BufferSize) -> None:
    """A 5.1 or 7.1 buffer keeps no more bytes than the bound of a DSD buffer."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    mass.config.get_raw_core_config_value.return_value = preset.value
    details = _details(channels)
    details.audio_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=192000, bit_depth=24, channels=channels
    )

    buffer, _seek = _new_buffer(mass, details, 0, "test", stream_channels=lambda: channels)

    try:
        assert buffer.pcm_format.channels == channels
        retained = buffer.max_size_seconds * buffer.pcm_format.pcm_sample_size
        assert retained <= DSD_BUFFER_MAX_BYTES[preset]
        assert buffer.max_size_seconds < BUFFER_SIZE_MAP[preset]
    finally:
        await asyncio.gather(*scheduled_tasks)
        await buffer.clear()


@pytest.mark.parametrize(
    ("source_channels", "first", "then", "reused"),
    [
        # the output channels of the player changed, in either direction
        (6, 2, 6, False),
        (6, 6, 2, False),
        (8, 6, 8, False),
        (8, 8, 6, False),
        # the buffer holds what the stream asks of it as before
        (6, 6, 6, True),
        (2, 2, 6, True),
        (1, 2, 8, True),
        (6, 6, 8, True),
    ],
)
async def test_a_buffer_is_reused_only_in_the_width_its_stream_asks(
    source_channels: int, first: int, then: int, reused: bool
) -> None:
    """A buffer made before the channel count of its stream changed is not played again."""
    mass, _start_analysis, scheduled_tasks = _make_mass_for_get_buffer()
    details = _details(source_channels, duration=4)
    stream_channels = first

    async def source(
        _details: StreamDetails, pcm_format: AudioFormat, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        for _ in range(4):
            yield bytes(pcm_format.pcm_sample_size)

    mass.streams.audio.get_media_stream = source

    first_buffer = await AudioBuffer.get_buffer(
        mass, details, wait_ready=True, reason="test", stream_channels=lambda: stream_channels
    )
    stream_channels = then
    second_buffer = await AudioBuffer.get_buffer(
        mass, details, wait_ready=True, reason="test", stream_channels=lambda: stream_channels
    )

    try:
        assert first_buffer.is_valid() is reused
        assert (second_buffer is first_buffer) is reused
        assert details.buffer is second_buffer
        assert second_buffer.is_valid()
        assert second_buffer.pcm_format.channels == (
            then if source_channels > 2 and then <= source_channels else min(source_channels, 6)
        )
    finally:
        await asyncio.gather(*scheduled_tasks)
        await first_buffer.clear()
        await second_buffer.clear()
