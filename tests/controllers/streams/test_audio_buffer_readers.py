"""Tests for who may read the audio of an AudioBuffer: the server itself, but no provider."""

from __future__ import annotations

import asyncio
import logging
from types import FunctionType
from typing import TYPE_CHECKING, cast

import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.errors import ProviderPermissionDenied
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import BufferMode
from music_assistant.helpers import provider_callers

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    type Reader = Callable[[AudioBuffer], Awaitable[bytes]]

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16, channels=1
)
SECONDS = [bytes([value]) * PCM_FORMAT.pcm_sample_size for value in (1, 2)]

SERVER = "music_assistant.controllers.streams.audio_analysis"


async def _chunks(buffer: AudioBuffer) -> bytes:
    return b"".join([await buffer.read_chunk_for_analysis(number) for number in (0, 1)])


async def _chunks_in_time(buffer: AudioBuffer) -> bytes:
    reads = (asyncio.wait_for(buffer.read_chunk_for_analysis(number), 5) for number in (0, 1))
    return b"".join([await read for read in reads])


async def _raw_stream(buffer: AudioBuffer) -> bytes:
    return b"".join([chunk async for chunk in buffer.get_raw_stream()])


async def _stream(buffer: AudioBuffer) -> bytes:
    return b"".join([chunk async for chunk in buffer.get_stream(buffer.pcm_format)])


READERS = [_chunks, _chunks_in_time, _raw_stream, _stream]


def _as_code_of(module: str, reader: Reader) -> Reader:
    """Return a reader as if it was written in the module with the given name."""
    function = cast("FunctionType", reader)
    return cast("Reader", FunctionType(function.__code__, {**globals(), "__name__": module}))


@pytest.fixture(autouse=True)
def nothing_refused_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start without a refusal that is in the log already."""
    monkeypatch.setattr(provider_callers, "_logged_refusals", set())


@pytest.fixture(params=[BufferMode.SEEKABLE, BufferMode.ROLLING])
async def buffer(request: pytest.FixtureRequest) -> AudioBuffer:
    """Return a buffer that holds a whole item."""
    buffer = AudioBuffer(PCM_FORMAT, mode=request.param)
    for chunk in SECONDS:
        await buffer._put(chunk)
    await buffer._set_eof()
    return buffer


@pytest.mark.parametrize("reader", READERS)
async def test_only_the_server_reads_the_audio(buffer: AudioBuffer, reader: Reader) -> None:
    """The same code is refused in a provider, which costs the server none of the audio."""
    for module in ("music_assistant.providers.bars", "music_assistant.providers.bars.relay"):
        with pytest.raises(ProviderPermissionDenied) as err:
            await _as_code_of(module, reader)(buffer)

        # it tells who it was, and what to use instead
        assert "Provider bars " in str(err.value)
        assert "mass.streams.visualizer" in str(err.value)
        assert "audio analysis provider" in str(err.value)

    assert await _as_code_of(SERVER, reader)(buffer) == b"".join(SECONDS)


async def test_every_provider_that_reads_is_logged_once(
    buffer: AudioBuffer, caplog: pytest.LogCaptureFixture
) -> None:
    """A maker finds the refusal in the log once, also when their code hides it and tries on."""
    for provider in ("bars", "lights", "bars"):
        for reader in READERS:
            with pytest.raises(ProviderPermissionDenied):
                await _as_code_of(f"music_assistant.providers.{provider}", reader)(buffer)

    errors = [record.message for record in caplog.records if record.levelno == logging.ERROR]
    assert [error.split(" may not ")[0] for error in errors] == ["Provider bars", "Provider lights"]
