"""
Tests for the stream without a length that the flow stream of a queue goes out as.

While it is written the response counts among the open streams of its queue, so a session that
moves on can abort it. A request whose session moved on while its stream was set up ends without
audio. An encode that fails while the stream is written ends the response and leaves what comes
next to the player. The audio overlay of the queue rides on the flow stream.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import AudioError

from music_assistant.controllers.streams import controller as controller_mod
from music_assistant.models.player_protocol import PlaybackQuirk
from tests.controllers.streams.route_rig import (
    PCM_16,
    WAV_16,
    FakeStreamResponse,
    FfmpegArgsCaptured,
    flow_handler_stopping_at_encode,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@pytest.mark.parametrize("zero_size", [False, True])
async def test_flow_wav_header_follows_the_player_protocol(
    monkeypatch: pytest.MonkeyPatch, zero_size: bool
) -> None:
    """The output protocol selects the unknown data size for its own WAV stream."""
    controller, request, _ = flow_handler_stopping_at_encode(monkeypatch, is_realtime=False)
    request.match_info["fmt"] = "wav"
    controller.audio.get_output_format.return_value = WAV_16
    player = controller.mass.players.get_output_protocol.return_value
    player.playback_quirks = {PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE} if zero_size else set()
    encode = MagicMock(side_effect=FfmpegArgsCaptured)
    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", encode)

    with pytest.raises(FfmpegArgsCaptured):
        await controller.serve_queue_flow_stream(request)

    assert encode.call_args.kwargs["zero_wav_data_size"] is zero_size


async def test_a_flow_response_counts_as_open_while_it_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep of a session that moves on finds it, and it is gone once it ended."""
    controller, request, _ = flow_handler_stopping_at_encode(monkeypatch, is_realtime=False)
    seen: list[tuple[list[Any], int]] = []

    async def _encoded_audio(**_kwargs: Any) -> AsyncGenerator[bytes]:
        for _ in range(2):
            open_streams = list(
                controller._queue_stream_requests._open_streams.get("queue-1") or []
            )
            seen.append((open_streams, controller._active_output_streams))
            yield b"a" * 1000

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _encoded_audio)

    await controller.serve_queue_flow_stream(request)

    assert seen == [([("session-1", request)], 1)] * 2
    assert controller._queue_stream_requests._open_streams == {}
    assert controller._active_output_streams == 0


async def test_a_flow_request_whose_session_moved_on_during_its_setup_streams_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its response ends without audio and without a lead-out, and leaves no open stream."""
    controller, request, _ = flow_handler_stopping_at_encode(monkeypatch, is_realtime=False)
    controller.mass.players.get_output_protocol.return_value.playback_quirks.add(
        PlaybackQuirk.REQUIRES_CONTENT_LENGTH
    )
    controller._queue_stream_requests.finish_flow_stream = AsyncMock()
    queue_data = controller.mass.player_queues.queue_data.return_value
    written: list[bytes] = []

    async def _encoded_audio(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"a" * 1000

    def _session_moves_on(**_kwargs: Any) -> None:
        queue_data.session_id = "session-2"

    async def _record(_self: Any, chunk: bytes) -> None:
        written.append(chunk)

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _encoded_audio)
    monkeypatch.setattr(FakeStreamResponse, "write", _record)
    controller._update_audio_processing_context.side_effect = _session_moves_on

    await controller.serve_queue_flow_stream(request)

    assert written == []
    assert controller._queue_stream_requests._stream_bytes_sent == {}
    assert controller._queue_stream_requests._open_streams == {}
    assert controller._active_output_streams == 0
    controller._queue_stream_requests.finish_flow_stream.assert_not_awaited()


async def test_a_flow_stream_whose_encode_fails_ends_its_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The failure is logged once and the connection closed, without a lead-out or a restart.

    The player is still connected when the handler returns: aiohttp closes the connection after.
    """
    controller, request, _ = flow_handler_stopping_at_encode(monkeypatch, is_realtime=False)
    controller.mass.players.get_output_protocol.return_value.playback_quirks.add(
        PlaybackQuirk.REQUIRES_CONTENT_LENGTH
    )
    controller._queue_stream_requests.finish_flow_stream = AsyncMock()
    request.transport = MagicMock()

    async def _failing_encode(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"a" * 1000
        raise AudioError("Error while feeding audio to FFmpeg") from AudioError("mix failed")

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _failing_encode)

    resp = await controller.serve_queue_flow_stream(request)

    assert resp.force_closed
    controller.logger.error.assert_called_once()
    assert str(controller.logger.error.call_args.args[-1]) == "mix failed"
    controller._queue_stream_requests.finish_flow_stream.assert_not_awaited()
    controller.mass.call_later.assert_not_called()
    assert controller._queue_stream_requests._open_streams == {}
    assert controller._active_output_streams == 0


async def test_the_flow_stream_carries_the_overlay_of_its_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The overlay is mixed into the flow audio of the session, and the processing shows it."""
    controller, request, seen = flow_handler_stopping_at_encode(monkeypatch, is_realtime=False)
    queue = controller.mass.player_queues.get.return_value
    queue.overlay_enabled = True
    queue.overlay_source = MagicMock()
    flow_audio, mixed_audio = MagicMock(), MagicMock()
    controller.audio.get_queue_flow_stream = MagicMock(return_value=flow_audio)
    controller.audio.get_overlay_mixed_stream = MagicMock(return_value=mixed_audio)

    def _capture_audio_input(**kwargs: Any) -> None:
        seen["audio_input"] = kwargs["audio_input"]
        raise FfmpegArgsCaptured

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _capture_audio_input)

    with pytest.raises(FfmpegArgsCaptured):
        await controller.serve_queue_flow_stream(request)

    controller.audio.get_queue_flow_stream.assert_called_once_with(
        queue=queue,
        start_queue_item=queue.current_item,
        pcm_format=PCM_16,
        session_id="session-1",
        consumer_connected=ANY,
        flow_layout=None,
    )
    assert controller.audio.select_flow_pcm_format.call_args.kwargs["overlay_active"] is True
    assert controller._update_audio_processing_context.call_args.kwargs["overlay_enabled"] is True
    controller.audio.get_overlay_mixed_stream.assert_called_once_with(queue, flow_audio, PCM_16)
    assert seen["audio_input"] is mixed_audio
