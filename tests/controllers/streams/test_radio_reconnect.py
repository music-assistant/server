"""
Tests for a player that reconnects to the radio stream it lost.

An Android player (such as Fully Kiosk) closes the stream of a radio station after a while
and asks for it again with a Range request for the bytes after those it holds; it gives up
on a new stream from the start. A new radio stream can not continue those bytes, so the
request is refused and the queue restarts the station.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from music_assistant_models.enums import MediaType
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.constants import IcyMetadata
from music_assistant.controllers.streams import controller as controller_mod
from tests.controllers.streams.route_rig import (
    FakeStreamResponse,
    PcmFormatRequested,
    single_item_handler_stopping_early,
)

ITEM_PATH = "/single/session-1/queue-1/item-1/player-1.aac"
OTHER_ITEM_PATH = "/single/session-1/queue-1/item-0/player-1.aac"
BYTES_SENT = 19_902_401


def _reconnect(
    *,
    range_start: int | None,
    path: str = ITEM_PATH,
    sent: tuple[str, int] = (ITEM_PATH, BYTES_SENT),
    method: str = "GET",
    media_type: MediaType = MediaType.RADIO,
) -> tuple[Any, MagicMock]:
    """
    Return a single item handler and a request of a player that got part of its stream.

    :param range_start: Start of the Range the request asks for, None for no Range.
    :param path: Path of the request.
    :param sent: The stream the player got and the bytes it was sent of it.
    :param method: HTTP method of the request.
    :param media_type: The media type of the queue item.
    """
    controller, request, _ = single_item_handler_stopping_early(
        is_realtime=True, media_type=media_type
    )
    controller._queue_stream_requests._stream_bytes_sent = {"player-1": sent}
    request.method = method
    request.path = path
    request.headers = {}
    if range_start is not None:
        # a negative start is a suffix range: the last bytes of the stream
        request.headers = {
            "Range": f"bytes={range_start}" if range_start < 0 else f"bytes={range_start}-"
        }
        request.http_range = slice(range_start, None)
    return controller, request


async def test_a_continuation_of_a_lost_radio_stream_is_refused_and_the_queue_restarts() -> None:
    """The player is told the stream ends there and gets the station again from the queue."""
    controller, request = _reconnect(range_start=BYTES_SENT)
    restart = controller.mass.player_queues.restart_lost_flow_stream
    restart.return_value = True

    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as exc_info:
        await controller.serve_queue_item_stream(request)

    assert exc_info.value.headers["Content-Range"] == f"bytes */{BYTES_SENT}"
    restart.assert_called_once_with("queue-1", "session-1", queue_item_id="item-1")
    controller.audio.claim_item.assert_not_called()
    assert controller._queue_stream_requests._open_streams == {}


async def test_past_the_restart_limit_a_radio_continuation_gets_a_new_stream() -> None:
    """A queue that does not restart serves the request as a new stream of the station."""
    controller, request = _reconnect(range_start=BYTES_SENT - 1000)
    restart = controller.mass.player_queues.restart_lost_flow_stream
    restart.return_value = False

    with pytest.raises(PcmFormatRequested):
        await controller.serve_queue_item_stream(request)

    restart.assert_called_once_with("queue-1", "session-1", queue_item_id="item-1")


@pytest.mark.parametrize(
    ("range_start", "sent", "method", "media_type"),
    [
        (None, (ITEM_PATH, BYTES_SENT), "GET", MediaType.RADIO),
        (0, (ITEM_PATH, BYTES_SENT), "GET", MediaType.RADIO),
        # more than the player was ever sent
        (BYTES_SENT + 1, (ITEM_PATH, BYTES_SENT), "GET", MediaType.RADIO),
        # a probe of the end of the stream
        (-128, (ITEM_PATH, BYTES_SENT), "GET", MediaType.RADIO),
        # the player got another stream than the one it asks for
        (1000, (OTHER_ITEM_PATH, BYTES_SENT), "GET", MediaType.RADIO),
        (BYTES_SENT, (ITEM_PATH, BYTES_SENT), "HEAD", MediaType.RADIO),
        # a track ends by itself: its Range requests are no continuation of a lost stream
        (BYTES_SENT, (ITEM_PATH, BYTES_SENT), "GET", MediaType.TRACK),
    ],
    ids=[
        "no_range",
        "range_from_start",
        "beyond_bytes_sent",
        "suffix_range",
        "another_stream",
        "probe",
        "track",
    ],
)
async def test_a_request_that_continues_no_lost_radio_stream_is_served(
    range_start: int | None, sent: tuple[str, int], method: str, media_type: MediaType
) -> None:
    """Only a GET that continues the radio stream the player got restarts the queue."""
    controller, request = _reconnect(
        range_start=range_start, sent=sent, method=method, media_type=media_type
    )

    with pytest.raises(PcmFormatRequested):
        await controller.serve_queue_item_stream(request)

    controller.mass.player_queues.restart_lost_flow_stream.assert_not_called()


async def test_a_radio_stream_records_every_byte_it_sends_its_player(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record holds the audio and the ICY metadata sent, by the player it went to."""
    controller, request, _ = single_item_handler_stopping_early(
        is_realtime=True, capture_ffmpeg=monkeypatch, media_type=MediaType.RADIO
    )
    controller._active_output_streams = 0
    controller._audio_analysis = MagicMock()
    controller._audio_analysis.shown_stream_metadata.return_value = StreamMetadata(title="Song")
    protocol = controller.mass.players.get_output_protocol.return_value
    protocol.icy_metadata = IcyMetadata.BASIC
    request.headers = {"Icy-MetaData": "1"}
    request.path = ITEM_PATH
    written: list[bytes] = []

    async def _encoded_audio(**_kwargs: Any) -> Any:
        for _ in range(3):
            yield b"a" * 100_000

    async def _record(_self: Any, chunk: bytes) -> None:
        written.append(chunk)

    monkeypatch.setattr(controller_mod, "get_ffmpeg_stream", _encoded_audio)
    monkeypatch.setattr(FakeStreamResponse, "write", _record)

    await controller.serve_queue_item_stream(request)

    total = sum(len(chunk) for chunk in written)
    assert total > 300_000
    assert controller._queue_stream_requests._stream_bytes_sent == {"player-1": (ITEM_PATH, total)}
