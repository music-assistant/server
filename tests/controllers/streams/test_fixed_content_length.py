"""Tests for the Content-Length the queue streams advertise to a player."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiohttp import HttpVersion, HttpVersion10, HttpVersion11, web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlaybackState,
    StreamType,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import PlaybackMethod
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.queue_stream_requests import QueueStreamRequests
from music_assistant.helpers.audio import calculate_content_length
from tests.common import MockProtocol, MockProvider
from tests.controllers.streams.route_rig import real_streams_controller

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

QUEUE_ID = "q1"
SESSION_ID = "sess1"
PLAYER_ID = "player1"
ITEM_ID = "item1"
OUTPUT_FORMAT = AudioFormat(content_type=ContentType.FLAC, sample_rate=44100)
PLACEHOLDER_LENGTH = calculate_content_length(OUTPUT_FORMAT, 12 * 3600)
# the methods the controller leaves a mock in these tests, and why
CONTROLLER_STUBS = {
    "get_crossfade_mode": "the queue has no crossfade",
    "serves_as_file": "the player gets a stream, not a file",
    "_queue_stream_requests._requested_item_ids": "no other request holds the item",
    "_get_flow_start_item": "the flow starts at the item of the test",
    "_select_item_crossfade_mode": (
        "not exercised by these tests yet: the PCM format is asked for as if crossfading"
    ),
    "_item_audio_input": "not exercised by these tests yet",
    "_queue_stream_requests._ended_item_ids": "not exercised by these tests yet",
    "_queue_stream_requests.mark_served_to_end": "not exercised by these tests yet",
    "_update_audio_processing_context": "not exercised by these tests yet",
    "_log_request": "not exercised by these tests yet",
    "_icy_framing": "not exercised by these tests yet",
    "flow_stream_blends_items": "not exercised by these tests yet",
}
MATCH_INFO = {
    "session_id": SESSION_ID,
    "queue_id": QUEUE_ID,
    "queue_item_id": ITEM_ID,
    "player_id": PLAYER_ID,
    "fmt": "flac",
}


class _TrackByTrackProtocol(MockProtocol):
    """A protocol that needs a content length and plays a queue one item at a time."""

    @property
    def requires_content_length(self) -> bool:
        """Return that the player needs a content length."""
        return True

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return track by track only."""
        return {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """Return track by track."""
        return PlaybackMethod.TRACK_BY_TRACK


def _queue_item(duration: int | None) -> QueueItem:
    """
    Build a queue item with resolved stream details.

    :param duration: The duration of the item, None when it is unknown.
    """
    queue_item = QueueItem(
        queue_id=QUEUE_ID, queue_item_id=ITEM_ID, name=ITEM_ID, duration=duration
    )
    queue_item.streamdetails = StreamDetails(
        provider="local--1",
        item_id=ITEM_ID,
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        media_type=MediaType.TRACK,
        stream_type=StreamType.LOCAL_FILE,
        path="/music/item1.flac",
        duration=duration,
    )
    return queue_item


def _controller(queue_item: QueueItem, fixed_content_length: bool) -> Any:
    """
    Build a bare streams controller serving one queue that holds the given item.

    :param queue_item: The queue item the player asks for.
    :param fixed_content_length: Whether the player needs a content length.
    """
    queue_data = PlayerQueueData(
        queue=MagicMock(queue_id=QUEUE_ID, display_name="Queue"),
        items=[queue_item],
        session_id=SESSION_ID,
    )
    ctrl = real_streams_controller(MagicMock(), MagicMock(), CONTROLLER_STUBS)
    player = (
        _TrackByTrackProtocol(MockProvider("test", mass=ctrl.mass), PLAYER_ID, "Player")
        if fixed_content_length
        else MagicMock(requires_content_length=False)
    )
    ctrl._active_output_streams = 0
    ctrl._queue_stream_requests._requested_item_ids.return_value = set()
    ctrl._queue_stream_requests.release_abandoned_item_sources = AsyncMock()
    ctrl.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    ctrl._get_flow_start_item.return_value = queue_item
    ctrl.mass.player_queues.get.return_value = queue_data.queue
    ctrl.mass.player_queues.queue_data.return_value = queue_data
    ctrl.mass.player_queues.get_item.return_value = queue_item
    ctrl.mass.player_queues.flow_stream_finished.return_value = False
    ctrl.mass.players.get_output_protocol.return_value = player
    ctrl.mass.config.get_raw_core_config_value.return_value = 8
    ctrl.mass.config.get_raw_player_config_value.return_value = "disabled"
    pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100)
    ctrl.audio.select_pcm_format = AsyncMock(return_value=pcm_format)
    ctrl.audio.select_flow_pcm_format = AsyncMock(return_value=pcm_format)
    ctrl.audio.get_output_format = AsyncMock(return_value=OUTPUT_FORMAT)
    ctrl.audio.fade_into_pending.return_value = False
    ctrl.serves_as_file.return_value = False
    return ctrl


async def _serve_item(ctrl: Any, version: HttpVersion = HttpVersion11) -> web.StreamResponse:
    """
    Answer a player's probe of the single item stream and return the prepared response.

    :param ctrl: The streams controller.
    :param version: The HTTP version the player speaks.
    """
    request = make_mocked_request(
        "HEAD", "/single/item.flac", match_info=MATCH_INFO, version=version
    )
    return await StreamsController.serve_queue_item_stream(ctrl, request)


async def _stream_item(ctrl: Any) -> web.StreamResponse:
    """
    Stream the single item to a player that reads it to its end, and return the response.

    :param ctrl: The streams controller.
    """

    async def _encoded(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"\0" * 1024

    writer = Mock(
        write=AsyncMock(), write_headers=AsyncMock(), write_eof=AsyncMock(), drain=AsyncMock()
    )
    request = make_mocked_request("GET", "/single/item.flac", match_info=MATCH_INFO, writer=writer)
    with patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _encoded):
        return await StreamsController.serve_queue_item_stream(ctrl, request)


async def _serve_flow(ctrl: Any, version: HttpVersion = HttpVersion11) -> web.StreamResponse:
    """
    Answer a player's probe of the flow stream and return the prepared response.

    :param ctrl: The streams controller.
    :param version: The HTTP version the player speaks.
    """
    request = make_mocked_request("HEAD", "/flow/item.flac", match_info=MATCH_INFO, version=version)
    return await StreamsController.serve_queue_flow_stream(ctrl, request)


def test_the_trait_protocol_plays_single_items() -> None:
    """The protocol of these tests gets a stream per item, not the continuous stream."""
    ctrl = _controller(_queue_item(duration=180), fixed_content_length=True)

    assert not ctrl.mass.players.get_output_protocol.return_value.flow_mode


@pytest.mark.parametrize("duration", [180, None], ids=["duration", "no duration"])
async def test_a_track_that_is_no_file_gets_the_placeholder_length(duration: int | None) -> None:
    """A track that is no file is announced with a length it will never reach."""
    ctrl = _controller(_queue_item(duration=duration), fixed_content_length=True)

    resp = await _serve_item(ctrl)

    assert resp.content_length == PLACEHOLDER_LENGTH


async def test_a_flow_stream_gets_the_placeholder_length() -> None:
    """The flow stream of a player that needs a fixed length gets the placeholder length."""
    ctrl = _controller(_queue_item(duration=180), fixed_content_length=True)

    resp = await _serve_flow(ctrl)

    assert resp.content_length == PLACEHOLDER_LENGTH


@pytest.mark.parametrize("fixed_content_length", [True, False], ids=["trait", "no trait"])
async def test_the_connection_closes_when_the_audio_ends_short_of_the_length(
    fixed_content_length: bool,
) -> None:
    """
    A player given a length the track never reaches is not left waiting for the rest.

    The connection closes once the player played the item out, after the route's cleanup.
    """
    queue_item = _queue_item(duration=180)
    ctrl = _controller(queue_item, fixed_content_length)
    cleaned_up_before_close: list[bool] = []
    if fixed_content_length:
        queue = ctrl.mass.player_queues.queue_data.return_value.queue
        queue.state = PlaybackState.PLAYING
        queue.current_item = queue_item
        ctrl._queue_stream_requests._item_played_out = partial(
            QueueStreamRequests._item_played_out, ctrl._queue_stream_requests
        )

        async def _finish_item_stream(*args: Any) -> None:
            cleaned_up_before_close.append(
                ctrl._queue_stream_requests._ended_item_ids.return_value.add.called
            )
            await QueueStreamRequests.finish_item_stream(ctrl._queue_stream_requests, *args)

        ctrl._queue_stream_requests.finish_item_stream = _finish_item_stream

    resp = await _stream_item(ctrl)

    assert resp.content_length == (PLACEHOLDER_LENGTH if fixed_content_length else None)
    assert resp.keep_alive is not fixed_content_length
    assert cleaned_up_before_close == ([True] if fixed_content_length else [])


@pytest.mark.parametrize("serve", [_serve_item, _serve_flow], ids=["item", "flow"])
@pytest.mark.parametrize("duration", [180, None], ids=["duration", "no duration"])
@pytest.mark.parametrize("version", [HttpVersion10, HttpVersion11], ids=["http10", "http11"])
async def test_no_length_and_no_forced_chunking_without_the_trait(
    serve: Any, duration: int | None, version: HttpVersion
) -> None:
    """Without the trait a player gets no length and chunking is left to the HTTP version."""
    ctrl = _controller(_queue_item(duration=duration), fixed_content_length=False)

    resp = await serve(ctrl, version)

    assert resp.prepared
    assert resp.content_length is None
    assert not resp.chunked
