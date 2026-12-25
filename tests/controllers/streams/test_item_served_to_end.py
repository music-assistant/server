"""
Tests for the end of the stream of a single queue item.

The record of the items whose audio went out to a player in full, and the hold that keeps the
connection of a player that needs a content length open until it played the item out.
"""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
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

from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.constants import STREAM_MAX_LEAD_OUT_SECONDS
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.queue_stream_requests import QueueStreamRequests
from music_assistant.models.player_protocol import PlaybackQuirk
from tests.common import pass_live_dsp_through
from tests.controllers.streams.route_rig import real_streams_controller

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

QUEUE_ID = "q1"
SESSION_ID = "sess1"
PLAYER_ID = "player1"
ITEM_ID = "item1"
CHUNK = b"\0" * 1024
CHUNKS = 4
# the methods the controller of the item route leaves a mock in these tests, and why
ROUTE_STUBS = {
    "get_crossfade_mode": "the queue has no crossfade",
    "serves_as_file": "the player gets a stream, not a file",
    "_queue_stream_requests._requested_item_ids": "no other request holds the item",
    "_queue_stream_requests.mark_served_to_end": (
        "a spy on purpose: tests check which items were served to their end"
    ),
    "_queue_stream_requests.finish_item_stream": (
        "a spy on purpose: tests check whether the stream was held"
    ),
    "_select_item_crossfade_mode": (
        "not exercised by these tests yet: the PCM format is asked for as if crossfading"
    ),
    "_item_audio_input": "not exercised by these tests yet",
    "_queue_stream_requests._ended_item_ids": "not exercised by these tests yet",
    "_serve_file": "not exercised by these tests yet",
    "_update_audio_processing_context": "not exercised by these tests yet",
    "_log_request": "not exercised by these tests yet",
}
# the methods the controller that hands an item's stream to a player provider leaves a mock
DIRECT_STUBS = {
    "_queue_stream_requests.mark_served_to_end": (
        "a spy on purpose: tests check which items were served to their end"
    ),
}


def _controller(queue_item: QueueItem) -> Any:
    """
    Build a bare streams controller serving one queue that holds the given item.

    :param queue_item: The queue item the player asks for.
    """
    queue_data = PlayerQueueData(
        queue=MagicMock(queue_id=QUEUE_ID, display_name="Queue"),
        items=[queue_item],
        session_id=SESSION_ID,
    )
    player = MagicMock()
    player.stop_called = False
    player.playback_quirks = set()

    ctrl = real_streams_controller(MagicMock(), MagicMock(), ROUTE_STUBS)
    ctrl.logger = MagicMock()
    ctrl._active_output_streams = 0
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
        return_value=AudioFormat(content_type=ContentType.FLAC, sample_rate=44100)
    )
    ctrl.audio.fade_into_pending.return_value = False
    pass_live_dsp_through(ctrl.audio)
    ctrl.serves_as_file.return_value = False
    return ctrl


def _queue_item() -> QueueItem:
    """Build a queue item with resolved stream details."""
    queue_item = QueueItem(queue_id=QUEUE_ID, queue_item_id=ITEM_ID, name=ITEM_ID, duration=180)
    queue_item.streamdetails = StreamDetails(
        provider="local--1",
        item_id=ITEM_ID,
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        media_type=MediaType.TRACK,
        stream_type=StreamType.LOCAL_FILE,
        path="/music/item1.flac",
        duration=180,
    )
    return queue_item


async def _encoded(**_kwargs: Any) -> AsyncGenerator[bytes]:
    """Yield the encoded audio of the item."""
    for _ in range(CHUNKS):
        yield CHUNK


async def _serve(ctrl: Any, writes_before_drop: int | None) -> None:
    """
    Serve the item to a player.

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
        f"/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.flac",
        match_info={
            "session_id": SESSION_ID,
            "queue_id": QUEUE_ID,
            "queue_item_id": ITEM_ID,
            "player_id": PLAYER_ID,
            "fmt": "flac",
        },
        writer=writer,
    )
    with patch("music_assistant.controllers.streams.controller.get_ffmpeg_stream", _encoded):
        await StreamsController.serve_queue_item_stream(ctrl, request)


async def test_an_item_stream_the_player_read_to_its_end_was_served_to_its_end() -> None:
    """A player that read the stream of an item to its end got all of its audio."""
    ctrl = _controller(_queue_item())

    await _serve(ctrl, writes_before_drop=None)

    ctrl._queue_stream_requests.mark_served_to_end.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )


async def test_an_item_stream_the_player_left_early_was_not_served_to_its_end() -> None:
    """A player that hung up got only part of the item."""
    ctrl = _controller(_queue_item())

    await _serve(ctrl, writes_before_drop=2)

    ctrl._queue_stream_requests.mark_served_to_end.assert_not_called()


async def test_an_item_stream_whose_source_failed_was_not_served_to_its_end() -> None:
    """A source that failed ended the stream before the end of the item."""
    queue_item = _queue_item()
    assert queue_item.streamdetails is not None
    queue_item.streamdetails.stream_error = True
    ctrl = _controller(queue_item)

    await _serve(ctrl, writes_before_drop=None)

    ctrl._queue_stream_requests.mark_served_to_end.assert_not_called()


def test_the_record_holds_the_items_of_the_latest_session() -> None:
    """What an earlier session served to its end says nothing about the session after it."""
    ctrl = real_streams_controller(MagicMock(), MagicMock(), {})

    ctrl._queue_stream_requests.mark_served_to_end(QUEUE_ID, "s1", "a")

    assert ctrl.served_to_end(QUEUE_ID, "s1", "a")
    assert not ctrl.served_to_end(QUEUE_ID, "s1", "b")
    assert not ctrl.served_to_end(QUEUE_ID, "s2", "a")
    assert not ctrl.served_to_end("other", "s1", "a")

    ctrl._queue_stream_requests.mark_served_to_end(QUEUE_ID, "s2", "b")

    assert ctrl.served_to_end(QUEUE_ID, "s2", "b")
    assert not ctrl.served_to_end(QUEUE_ID, "s1", "a")


def _direct_controller() -> Any:
    """Return a streams controller that hands the stream of an item to a player provider."""
    ctrl = real_streams_controller(MagicMock(), MagicMock(), DIRECT_STUBS)
    ctrl.logger = MagicMock()
    ctrl.mass.player_queues.queue_data_or_none.return_value.session_id = SESSION_ID
    return ctrl


async def _three_chunks() -> AsyncGenerator[bytes]:
    """Yield the audio of an item."""
    for _ in range(3):
        yield b"\0" * 1024


async def test_a_direct_stream_read_to_its_end_was_served_to_its_end() -> None:
    """A player provider that read the stream of an item to its end got all of its audio."""
    ctrl = _direct_controller()
    queue_item = _queue_item()

    async with aclosing(
        ctrl._follow_single_item_stream(
            _three_chunks(), queue_item, SESSION_ID, loads_next=True, faded_in=False
        )
    ) as stream:
        async for _chunk in stream:
            pass

    ctrl._queue_stream_requests.mark_served_to_end.assert_called_once_with(
        QUEUE_ID, SESSION_ID, ITEM_ID
    )


async def test_a_direct_stream_left_early_was_not_served_to_its_end() -> None:
    """A player provider that stopped reading got only part of the item."""
    ctrl = _direct_controller()
    queue_item = _queue_item()

    async with aclosing(
        ctrl._follow_single_item_stream(
            _three_chunks(), queue_item, SESSION_ID, loads_next=True, faded_in=False
        )
    ) as stream:
        async for _chunk in stream:
            break

    ctrl._queue_stream_requests.mark_served_to_end.assert_not_called()


async def test_a_direct_stream_of_a_superseded_session_was_not_served_to_its_end() -> None:
    """A stream that ends because playback moved on did not reach the end of its item."""
    ctrl = _direct_controller()
    queue_data = ctrl.mass.player_queues.queue_data_or_none.return_value
    queue_item = _queue_item()

    async with aclosing(
        ctrl._follow_single_item_stream(
            _three_chunks(), queue_item, SESSION_ID, loads_next=True, faded_in=False
        )
    ) as stream:
        async for _chunk in stream:
            # a new load after the first chunk went out
            queue_data.session_id = "s2"

    ctrl._queue_stream_requests.mark_served_to_end.assert_not_called()


async def test_an_item_stream_to_a_player_that_needs_a_length_is_held_after_the_cleanup() -> None:
    """The stream is held open for the player to play it out, once the route cleaned up."""
    ctrl = _controller(_queue_item())
    player = ctrl.mass.players.get_output_protocol.return_value
    player.playback_quirks.add(PlaybackQuirk.REQUIRES_CONTENT_LENGTH)
    cleaned_up_before_hold: list[bool] = []

    async def _hold(*_args: Any) -> None:
        cleaned_up_before_hold.append(
            ctrl.audio.claim_item.return_value.called
            and ctrl._queue_stream_requests._ended_item_ids.return_value.add.called
        )

    ctrl._queue_stream_requests.finish_item_stream = AsyncMock(side_effect=_hold)

    await _serve(ctrl, writes_before_drop=None)

    ctrl._queue_stream_requests.finish_item_stream.assert_awaited_once()
    assert cleaned_up_before_hold == [True]


async def test_an_item_stream_to_another_player_is_not_held() -> None:
    """A player that needs no content length gets its stream ended without a hold."""
    ctrl = _controller(_queue_item())
    ctrl._queue_stream_requests.finish_item_stream = AsyncMock()

    await _serve(ctrl, writes_before_drop=None)

    ctrl._queue_stream_requests.finish_item_stream.assert_not_awaited()


async def test_a_file_is_not_held() -> None:
    """A track served as a file declares its real length and needs no hold."""
    ctrl = _controller(_queue_item())
    ctrl.mass.players.get_output_protocol.return_value.playback_quirks.add(
        PlaybackQuirk.REQUIRES_CONTENT_LENGTH
    )
    ctrl.serves_as_file.return_value = True
    ctrl._serve_file = AsyncMock()
    ctrl._queue_stream_requests.finish_item_stream = AsyncMock()

    await _serve(ctrl, writes_before_drop=None)

    ctrl._serve_file.assert_awaited_once()
    ctrl._queue_stream_requests.finish_item_stream.assert_not_awaited()


class _PlayOut:
    """A held item stream whose player plays one second of the stream per second waited."""

    def __init__(self, seconds_streamed: float, speed: float = 1.0) -> None:
        """
        Set up a played item and its player.

        :param seconds_streamed: Seconds of the item the stream sent.
        :param speed: The playback speed of the item.
        """
        self.queue_item = _queue_item()
        assert self.queue_item.streamdetails is not None
        self.queue_item.streamdetails.seconds_streamed = seconds_streamed
        self.queue_item.extra_attributes["playback_speed"] = speed
        self.queue_data = PlayerQueueData(
            queue=MagicMock(
                queue_id=QUEUE_ID, state=PlaybackState.PLAYING, current_item=self.queue_item
            ),
            items=[self.queue_item],
            session_id=SESSION_ID,
        )
        self.protocol = MagicMock(corrected_elapsed_time=0.0)
        self.request = MagicMock()
        self.resp = MagicMock()
        self.ctrl = real_streams_controller(MagicMock(), MagicMock(), {})
        self.waits = 0

    async def _wait(self, _seconds: float) -> None:
        self.waits += 1
        self.protocol.corrected_elapsed_time += 1

    async def run(self) -> None:
        """Hold the stream until it ends."""
        with patch(
            "music_assistant.controllers.streams.queue_stream_requests.asyncio.sleep", self._wait
        ):
            await QueueStreamRequests.finish_item_stream(
                self.ctrl._queue_stream_requests,
                self.request,
                self.resp,
                self.queue_data,
                self.queue_item,
                SESSION_ID,
                self.protocol,
            )
        self.resp.force_close.assert_called_once()


@pytest.mark.parametrize("speed", [1.0, 1.5, 0.5])
async def test_the_hold_ends_once_the_item_played_out(speed: float) -> None:
    """The stream closes once the player played all it sent, whatever the speed of the item."""
    play_out = _PlayOut(seconds_streamed=30.5, speed=speed)
    play_out.protocol.corrected_elapsed_time = 0.0

    await play_out.run()

    # the streamed seconds and the position of the player are both in the time of the stream
    assert play_out.waits == 30


@pytest.mark.parametrize("change", ["session", "stop", "another item", "transport"])
async def test_the_hold_ends_once_playback_moved_on(change: str) -> None:
    """A new session, a stop, another item or a player that hung up ends the hold at once."""
    play_out = _PlayOut(seconds_streamed=30)
    queue = play_out.queue_data.queue
    if change == "session":
        play_out.queue_data.session_id = "sess2"
    elif change == "stop":
        queue.state = PlaybackState.IDLE
    elif change == "another item":
        queue.current_item = MagicMock(queue_item_id="item2")
    else:
        play_out.request.transport = None

    await play_out.run()

    assert play_out.waits == 0


async def test_the_hold_is_bounded() -> None:
    """A player that never plays the item out is let go after the bound of the flow hold."""
    play_out = _PlayOut(seconds_streamed=STREAM_MAX_LEAD_OUT_SECONDS * 10)

    await play_out.run()

    assert play_out.waits == STREAM_MAX_LEAD_OUT_SECONDS
