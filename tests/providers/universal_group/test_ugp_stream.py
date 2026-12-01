"""Tests for the pacing of the Universal Group Player stream."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.constants import PacingProfile, output_pacing_args
from music_assistant.models.media_capabilities import AudioSourceRefusedError
from music_assistant.providers.universal_group.ugp_stream import UGPStream
from tests.common import virtual_loop_clock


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
