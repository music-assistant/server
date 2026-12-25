"""Tests for the stream of the Universal Group Player."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.constants import PacingProfile, output_pacing_args
from music_assistant.models.media_capabilities import AudioSourceRefusedError
from music_assistant.providers.universal_group.constants import (
    MEMBER_WAIT_SECONDS,
    STREAM_CHUNK_SECONDS,
)
from music_assistant.providers.universal_group.ugp_stream import UGPStream
from tests.common import virtual_loop_clock

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=44100, bit_depth=32, channels=2
)
# the audio of a stream, one recognisable chunk after the other
CHUNKS = [bytes([number]) * 8 for number in range(40)]


def _stream_of(audio_source: AsyncGenerator[bytes]) -> UGPStream:
    """Return a group stream of an audio source."""
    return UGPStream(
        audio_source=audio_source,
        audio_format=PCM_FORMAT,
        base_pcm_format=PCM_FORMAT,
        queue_id="q",
        session_id="s",
    )


async def _paced(chunks: list[bytes], hold: asyncio.Event | None = None) -> AsyncGenerator[bytes]:
    """
    Yield chunks at the pace of playback.

    :param chunks: The chunks to yield.
    :param hold: Wait for this event before the first chunk, if given.
    """
    if hold is not None:
        await hold.wait()
    for chunk in chunks:
        await asyncio.sleep(STREAM_CHUNK_SECONDS)
        yield chunk


@contextmanager
def _runner_hands_the_source_over() -> Iterator[None]:
    """Let the runner of a group stream hand its source to the subscribers as it comes."""

    async def fake_ffmpeg_stream(**kwargs: Any) -> AsyncGenerator[bytes]:
        async for chunk in kwargs["audio_input"]:
            yield chunk

    with patch(
        "music_assistant.providers.universal_group.ugp_stream.get_ffmpeg_stream",
        fake_ffmpeg_stream,
    ):
        yield


@pytest.mark.parametrize("pacing", [None, *PacingProfile], ids=lambda pacing: str(pacing))
async def test_ugp_stream_is_paced_by_the_kind_of_its_source(pacing: PacingProfile | None) -> None:
    """
    The group stream is one continuous stream fanned out to all members.

    Its source is the raw PCM queue flow or another stream of the group's media, which
    carries no pacing of its own, so this ffmpeg is the single pacing point: at playback
    speed after the head start of that source, and that of the flow stream by default.
    """
    recorded: dict[str, Any] = {}
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=44100,
        bit_depth=32,
        channels=2,
    )

    async def fake_ffmpeg_stream(**kwargs: Any) -> AsyncGenerator[bytes]:
        recorded.update(kwargs)
        yield b"\x00" * 16

    async def audio_source() -> AsyncGenerator[bytes]:
        yield b"\x00" * 16

    stream = UGPStream(
        audio_source=audio_source(),
        audio_format=pcm_format,
        base_pcm_format=pcm_format,
        queue_id="q",
        session_id="s",
        **({} if pacing is None else {"pacing": pacing}),
    )
    with patch(
        "music_assistant.providers.universal_group.ugp_stream.get_ffmpeg_stream",
        fake_ffmpeg_stream,
    ):
        chunks = [chunk async for chunk in stream.subscribe_raw()]

    assert chunks == [b"\x00" * 16]
    assert recorded["extra_input_args"] == output_pacing_args(pacing or PacingProfile.BUFFERED)


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (AudioSourceRefusedError("No AirPlay client is streaming to this receiver"), False),
        (AudioError("Error while feeding audio to FFmpeg"), True),
    ],
    ids=["refused", "failed"],
)
async def test_only_a_source_that_fails_is_logged_as_an_error(
    error: AudioError, logged: bool
) -> None:
    """Only a failure is logged here: the streams controller logs a source refusing the group."""
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=44100,
        bit_depth=32,
        channels=2,
    )
    no_chunks: list[bytes] = []

    async def failing_ffmpeg_stream(**_kwargs: Any) -> AsyncGenerator[bytes]:
        for chunk in no_chunks:
            yield chunk
        raise error

    async def audio_source() -> AsyncGenerator[bytes]:
        yield b"\x00" * 16

    stream = UGPStream(
        audio_source=audio_source(),
        audio_format=pcm_format,
        base_pcm_format=pcm_format,
        queue_id="q",
        session_id="s",
    )
    with (
        patch(
            "music_assistant.providers.universal_group.ugp_stream.get_ffmpeg_stream",
            failing_ffmpeg_stream,
        ),
        patch("music_assistant.providers.universal_group.ugp_stream.LOGGER") as logger,
    ):
        chunks = [chunk async for chunk in stream.subscribe_raw()]

    # the members still get the end of the stream
    assert chunks == []
    assert logger.error.called is logged


@pytest.mark.parametrize("head_start", [0, 1.0])
async def test_a_head_start_is_silence_in_the_pcm_ahead_of_the_encoder(head_start: float) -> None:
    """A member that asks for a head start gets silence before the audio; any other none."""
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=44100,
        bit_depth=32,
        channels=2,
    )
    audio = b"\x01" * 64
    encoded: list[bytes] = []

    async def fake_ffmpeg_stream(**kwargs: Any) -> AsyncGenerator[bytes]:
        if "extra_input_args" in kwargs:
            # the runner of the group, which hands its subscribers the audio of the source
            async for chunk in kwargs["audio_input"]:
                yield chunk
            return
        # the encoder of the member
        assert kwargs["input_format"] == pcm_format
        async for chunk in kwargs["audio_input"]:
            encoded.append(chunk)
        yield b"encoded"

    async def audio_source() -> AsyncGenerator[bytes]:
        yield audio

    stream = UGPStream(
        audio_source=audio_source(),
        audio_format=pcm_format,
        base_pcm_format=pcm_format,
        queue_id="q",
        session_id="s",
    )
    output_format = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16)
    with (
        patch(
            "music_assistant.providers.universal_group.ugp_stream.get_ffmpeg_stream",
            fake_ffmpeg_stream,
        ),
        virtual_loop_clock(),
    ):
        chunks = [
            chunk async for chunk in stream.get_stream(output_format, head_start_s=head_start)
        ]

    assert chunks == [b"encoded"]
    silence = bytes(int(head_start * pcm_format.sample_rate) * 8)
    assert b"".join(encoded) == silence + audio


@pytest.mark.parametrize("zero_wav_data_size", [False, True])
async def test_the_encoder_of_a_member_gets_its_wav_data_size(zero_wav_data_size: bool) -> None:
    """The encoder of a member declares the unknown WAV data size its player asks for."""
    asked: list[bool] = []

    async def fake_ffmpeg_stream(**kwargs: Any) -> AsyncGenerator[bytes]:
        if "extra_input_args" not in kwargs:
            # the encoder of the member
            asked.append(kwargs["zero_wav_data_size"])
        async for chunk in kwargs["audio_input"]:
            yield chunk

    async def audio_source() -> AsyncGenerator[bytes]:
        yield b"\x01" * 64

    stream = _stream_of(audio_source())
    output_format = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16)
    with (
        patch(
            "music_assistant.providers.universal_group.ugp_stream.get_ffmpeg_stream",
            fake_ffmpeg_stream,
        ),
        virtual_loop_clock(),
    ):
        async for _ in stream.get_stream(output_format, zero_wav_data_size=zero_wav_data_size):
            pass

    assert asked == [zero_wav_data_size]


@pytest.mark.parametrize(
    "pcm_format",
    [
        PCM_FORMAT,
        AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16),
    ],
    ids=["32 bit float", "16 bit"],
)
async def test_the_shared_audio_goes_out_in_chunks_of_whole_frames(pcm_format: AudioFormat) -> None:
    """A member that misses chunks goes on at a frame boundary: every chunk holds whole frames."""
    recorded: dict[str, Any] = {}

    async def fake_ffmpeg_stream(**kwargs: Any) -> AsyncGenerator[bytes]:
        recorded.update(kwargs)
        yield b"\x00" * 16

    stream = UGPStream(
        audio_source=_paced([]),
        audio_format=pcm_format,
        base_pcm_format=pcm_format,
        queue_id="q",
        session_id="s",
    )
    with patch(
        "music_assistant.providers.universal_group.ugp_stream.get_ffmpeg_stream",
        fake_ffmpeg_stream,
    ):
        _ = [chunk async for chunk in stream.subscribe_raw()]

    frame_size = pcm_format.channels * pcm_format.bit_depth // 8
    assert recorded["chunk_size"] % frame_size == 0
    assert recorded["chunk_size"] == pytest.approx(
        pcm_format.sample_rate * STREAM_CHUNK_SECONDS * frame_size
    )


async def test_the_stream_plays_on_without_a_member_that_stops_taking_its_audio() -> None:
    """A member that reads no more holds the others up for one wait, not for as long as it lasts."""
    stream = _stream_of(_paced(CHUNKS))
    with _runner_hands_the_source_over(), virtual_loop_clock():
        loop = asyncio.get_running_loop()
        stalled = stream.subscribe_raw("Stalled")
        reader = stream.subscribe_raw("Reader")
        # the stalled member takes one chunk and no more
        first = asyncio.ensure_future(anext(stalled))
        started = loop.time()
        async with asyncio.timeout(60):
            received = [chunk async for chunk in reader]
        took = loop.time() - started

        assert await first == CHUNKS[0]
        assert received == CHUNKS
        # the stream waited for the stalled member once, on top of the length of the audio
        audio_seconds = len(CHUNKS) * STREAM_CHUNK_SECONDS
        assert MEMBER_WAIT_SECONDS <= took - audio_seconds < MEMBER_WAIT_SECONDS + 1
        # the stalled member finds the audio it had queued, and then the end
        assert [chunk async for chunk in stalled] == CHUNKS[1:11]


async def test_a_member_that_takes_its_audio_again_goes_on_with_what_plays_then() -> None:
    """A member the stream played on without misses that audio and gets what plays next."""
    more = asyncio.Event()

    async def audio_source() -> AsyncGenerator[bytes]:
        async for chunk in _paced(CHUNKS[:30]):
            yield chunk
        async for chunk in _paced(CHUNKS[30:], hold=more):
            yield chunk

    stream = _stream_of(audio_source())
    with (
        _runner_hands_the_source_over(),
        virtual_loop_clock(),
        patch("music_assistant.providers.universal_group.ugp_stream.LOGGER") as logger,
    ):
        stalled = stream.subscribe_raw("Stalled")
        reader = stream.subscribe_raw("Reader")
        first = asyncio.ensure_future(anext(stalled))
        caught_up: asyncio.Future[list[bytes]] | None = None
        received = []
        async with asyncio.timeout(60):
            async for chunk in reader:
                received.append(chunk)
                if chunk == CHUNKS[29]:
                    # the stalled member reads again, before more audio comes
                    caught_up = asyncio.ensure_future(_all_of(stalled))
                    more.set()
            assert caught_up is not None
            rest = await caught_up

    assert await first == CHUNKS[0]
    assert received == CHUNKS
    # what it had queued when it stopped, then the audio that came once it read again
    assert rest == CHUNKS[1:11] + CHUNKS[30:]
    assert [call.args for call in logger.info.call_args_list] == [
        ("%s stopped taking the audio of its group, which plays on without it", "Stalled"),
        ("%s takes the audio of its group again", "Stalled"),
    ]


async def test_the_stream_waits_while_no_member_takes_its_audio() -> None:
    """While no member takes audio, the stream waits for the first one that takes it again."""
    stream = _stream_of(_paced(CHUNKS))
    with _runner_hands_the_source_over(), virtual_loop_clock():
        first = stream.subscribe_raw("First")
        second = stream.subscribe_raw("Second")
        taken_by_first, taken_by_second = await asyncio.gather(anext(first), anext(second))
        assert taken_by_first == taken_by_second == CHUNKS[0]
        # neither member takes audio for a minute
        await asyncio.sleep(60)
        async with asyncio.timeout(60):
            received = [chunk async for chunk in first]
        # the other member, which still takes no audio, finds what it had queued
        rest = [chunk async for chunk in second]

    assert received == CHUNKS[1:]
    assert rest == CHUNKS[1:11]


async def test_a_stop_during_the_start_ends_the_stream_of_a_member() -> None:
    """A stop before the stream hands over its first audio ends the stream of its members."""
    stream = _stream_of(_paced(CHUNKS))
    with _runner_hands_the_source_over(), virtual_loop_clock():
        member = stream.subscribe_raw("Member")
        first = asyncio.ensure_future(anext(member, None))
        await asyncio.sleep(0.1)
        await stream.stop()
        async with asyncio.timeout(60):
            assert await first is None


async def test_a_member_that_comes_after_the_end_gets_no_audio() -> None:
    """A member that subscribes to a stream that has ended gets the end at once."""
    stream = _stream_of(_paced(CHUNKS[:3]))
    with _runner_hands_the_source_over(), virtual_loop_clock():
        assert [chunk async for chunk in stream.subscribe_raw("Member")] == CHUNKS[:3]
        async with asyncio.timeout(60):
            assert [chunk async for chunk in stream.subscribe_raw("Late")] == []


async def test_a_stop_ends_the_stream_at_once_for_a_member_that_takes_no_audio() -> None:
    """A stop does not wait for a member that does not read, and drops the audio it has queued."""
    stream = _stream_of(_paced(CHUNKS))
    with _runner_hands_the_source_over(), virtual_loop_clock():
        stalled = stream.subscribe_raw("Stalled")
        assert await anext(stalled) == CHUNKS[0]
        # its queue has filled up and the stream waits for it
        await asyncio.sleep(2)

        stop = asyncio.ensure_future(stream.stop())
        await asyncio.sleep(0.01)

        assert stop.done()
        assert stream.done
        assert [chunk async for chunk in stalled] == []


async def test_a_slow_member_gets_all_of_the_audio_before_the_end() -> None:
    """The end of the stream comes after the audio a member has yet to take."""

    async def audio_source() -> AsyncGenerator[bytes]:
        for chunk in CHUNKS:
            yield chunk

    stream = _stream_of(audio_source())
    received = []
    with _runner_hands_the_source_over(), virtual_loop_clock():
        async with asyncio.timeout(60):
            async for chunk in stream.subscribe_raw():
                received.append(chunk)
                # slower than the audio comes, without keeping the stream waiting too long
                await asyncio.sleep(MEMBER_WAIT_SECONDS / 5)

    assert received == CHUNKS


async def _all_of(audio: AsyncGenerator[bytes]) -> list[bytes]:
    """Return all the chunks of a stream."""
    return [chunk async for chunk in audio]
