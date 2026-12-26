"""
Tests for a request for a radio item that already streamed to its end.

A radio item whose source ended (a station that stops, a short clip) went out to its player in
full. A player that opens its stream again (Sonos reconnects to a stream url that ended) is
refused, and its queue moves past the item instead of replaying it over and over.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import IcyMetadata
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.kept_streams import KeptStreams
from tests.common import pass_live_dsp_through
from tests.controllers.streams.route_rig import (
    PcmFormatRequested,
    real_streams_controller,
    single_item_handler_stopping_early,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

QUEUE_ID = "q1"
SESSION_ID = "sess1"
PLAYER_ID = "player1"
ITEM_ID = "item1"
CHUNK = b"\0" * 1024
CHUNKS = 4
# the methods the controller of the item route leaves a mock in the requests of a playback, and why
ROUTE_STUBS = {
    "get_crossfade_mode": "the queue has no crossfade",
    "_queue_stream_requests._requested_item_ids": "no other request holds the item",
    "_select_item_crossfade_mode": "a radio item mixes into nothing here",
    "_item_audio_input": "the encode makes up the audio",
    "_queue_stream_requests._ended_item_ids": "not exercised by these tests",
    "_update_audio_processing_context": "not exercised by these tests",
    "_log_request": "not exercised by these tests",
}

# the path of a request in the rig that stops early, and the bytes its player got of it
ITEM_PATH = "/single/session-1/queue-1/item-1/player-1.mp3"
BYTES_SENT = 131_072


def _radio_controller() -> Any:
    """Build a streams controller serving one queue that holds a radio item."""
    queue_item = QueueItem(queue_id=QUEUE_ID, queue_item_id=ITEM_ID, name="Station", duration=None)
    queue_item.streamdetails = StreamDetails(
        provider="builtin",
        item_id=ITEM_ID,
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HTTP,
        path="http://example.com/clip.mp3",
    )
    queue_data = PlayerQueueData(
        queue=MagicMock(queue_id=QUEUE_ID, display_name="Queue"),
        items=[queue_item],
        session_id=SESSION_ID,
    )
    player = MagicMock(
        display_name="Player", playback_quirks=set(), icy_metadata=IcyMetadata.DISABLED
    )
    ctrl = real_streams_controller(MagicMock(), MagicMock(), ROUTE_STUBS)
    ctrl.logger = MagicMock()
    ctrl._active_output_streams = 0
    ctrl._block_streams = KeptStreams()
    ctrl._queue_stream_requests._requested_item_ids.return_value = set()
    ctrl._queue_stream_requests.release_abandoned_item_sources = AsyncMock()
    ctrl.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    ctrl.mass.player_queues.get.return_value = queue_data.queue
    ctrl.mass.player_queues.queue_data.return_value = queue_data
    ctrl.mass.player_queues.get_item.return_value = queue_item
    ctrl.mass.players.get_output_protocol.return_value = player
    ctrl.mass.config.get_raw_core_config_value.return_value = 8
    ctrl.audio.select_pcm_format = AsyncMock(
        return_value=AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100)
    )
    ctrl.audio.get_output_format = AsyncMock(
        return_value=AudioFormat(content_type=ContentType.MP3, sample_rate=44100)
    )
    ctrl.audio.fade_into_pending.return_value = False
    pass_live_dsp_through(ctrl.audio)
    return ctrl


async def _encoded(**_kwargs: Any) -> AsyncGenerator[bytes]:
    """Yield the encoded audio of the item."""
    for _ in range(CHUNKS):
        yield CHUNK


async def _request_stream(ctrl: Any, writes_before_drop: int | None) -> None:
    """
    Let the player ask for the stream of the radio item.

    :param ctrl: The streams controller.
    :param writes_before_drop: Writes the player takes before it closes the connection,
        or None when it reads the whole stream.
    """
    writer = Mock()
    writer.write_headers = AsyncMock()
    writer.write_eof = AsyncMock()
    writer.drain = AsyncMock()
    writes = 0

    async def _write(_data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes_before_drop is not None and writes > writes_before_drop:
            raise ConnectionResetError("Cannot write to closing transport")

    writer.write = AsyncMock(side_effect=_write)
    request = make_mocked_request(
        "GET",
        f"/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.mp3",
        match_info={
            "session_id": SESSION_ID,
            "queue_id": QUEUE_ID,
            "queue_item_id": ITEM_ID,
            "player_id": PLAYER_ID,
            "fmt": "mp3",
        },
        writer=writer,
    )
    with patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _encoded):
        await StreamsController.serve_queue_item_stream(ctrl, request)


def _request_after_the_end(
    *,
    served_in: str | None = "session-1",
    range_start: int | None = None,
    method: str = "GET",
    hls_part: str | None = None,
    media_type: MediaType = MediaType.RADIO,
) -> tuple[Any, MagicMock]:
    """
    Return a single item handler that stops early, and a request of a player that got the item.

    The player got `BYTES_SENT` bytes of the stream it asks for again.

    :param served_in: The session the item streamed to its end in, None when it did not.
    :param range_start: Start of the Range the request asks for, None for no Range.
    :param method: HTTP method of the request.
    :param hls_part: The part of an HLS stream the request asks for, None for the stream.
    :param media_type: The media type of the queue item.
    """
    controller, request, _ = single_item_handler_stopping_early(
        is_realtime=True, media_type=media_type
    )
    if served_in is not None:
        controller._queue_stream_requests.mark_served_to_end("queue-1", served_in, "item-1")
    controller._queue_stream_requests._stream_bytes_sent = {"player-1": (ITEM_PATH, BYTES_SENT)}
    request.method = method
    request.path = ITEM_PATH
    request.headers = {}
    if range_start is not None:
        request.headers = {"Range": f"bytes={range_start}-"}
        request.http_range = slice(range_start, None)
    if hls_part is not None:
        request.match_info["hls_part"] = hls_part
    return controller, request


async def test_a_reopened_radio_item_that_streamed_to_its_end_moves_the_queue_on() -> None:
    """
    Only a request that got all of the item counts, and the player opening it again is refused.

    A Sonos opens two requests at a start and drops the first after a little audio.
    """
    ctrl = _radio_controller()
    move_past = ctrl.mass.player_queues.move_past_ended_item

    await _request_stream(ctrl, writes_before_drop=1)
    assert not ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)
    await _request_stream(ctrl, writes_before_drop=None)
    assert ctrl.served_to_end(QUEUE_ID, SESSION_ID, ITEM_ID)
    move_past.assert_not_called()

    with pytest.raises(web.HTTPNotFound):
        await _request_stream(ctrl, writes_before_drop=None)

    move_past.assert_called_once_with(QUEUE_ID, SESSION_ID, ITEM_ID)


async def test_a_radio_item_that_streamed_to_its_end_is_refused_before_anything_opens() -> None:
    """The refusal claims no audio and leaves no open request behind."""
    controller, request = _request_after_the_end()

    with pytest.raises(web.HTTPNotFound):
        await controller.serve_queue_item_stream(request)

    controller.mass.player_queues.move_past_ended_item.assert_called_once_with(
        "queue-1", "session-1", "item-1"
    )
    controller.audio.claim_item.assert_not_called()
    assert controller._queue_stream_requests._open_streams == {}


async def test_a_resume_of_a_radio_item_that_streamed_to_its_end_moves_the_queue_on() -> None:
    """A player that resumes after the bytes it holds gets a 416, and no restart of the item."""
    controller, request = _request_after_the_end(range_start=BYTES_SENT)

    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as exc_info:
        await controller.serve_queue_item_stream(request)

    assert exc_info.value.headers["Content-Range"] == f"bytes */{BYTES_SENT}"
    controller.mass.player_queues.move_past_ended_item.assert_called_once_with(
        "queue-1", "session-1", "item-1"
    )
    controller.mass.player_queues.restart_lost_flow_stream.assert_not_called()


@pytest.mark.parametrize(
    ("served_in", "method", "hls_part", "media_type"),
    [
        # the player dropped the stream, or lost it, before it got all of it
        (None, "GET", None, MediaType.RADIO),
        ("session-0", "GET", None, MediaType.RADIO),
        ("session-1", "HEAD", None, MediaType.RADIO),
        ("session-1", "GET", "playlist.m3u8", MediaType.RADIO),
        ("session-1", "GET", None, MediaType.TRACK),
    ],
    ids=["not_to_its_end", "earlier_session", "probe", "hls_part", "track"],
)
async def test_a_request_for_an_item_that_did_not_end_for_the_player_is_served(
    served_in: str | None, method: str, hls_part: str | None, media_type: MediaType
) -> None:
    """Only a GET for the stream of a radio item that went out in full in its session is refused."""
    controller, request = _request_after_the_end(
        served_in=served_in, method=method, hls_part=hls_part, media_type=media_type
    )

    with pytest.raises(PcmFormatRequested):
        await controller.serve_queue_item_stream(request)

    controller.mass.player_queues.move_past_ended_item.assert_not_called()
