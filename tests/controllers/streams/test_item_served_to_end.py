"""Tests for the record of the queue items whose audio went out to a player in full."""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiohttp.test_utils import make_mocked_request
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.controller import StreamsController

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

QUEUE_ID = "q1"
SESSION_ID = "sess1"
PLAYER_ID = "player1"
ITEM_ID = "item1"
CHUNK = b"\0" * 1024
CHUNKS = 4


def _controller(queue_item: QueueItem) -> MagicMock:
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
    player.requires_content_length = False

    ctrl = MagicMock()
    ctrl._open_item_streams = {}
    ctrl._ended_item_streams = {}
    ctrl._active_output_streams = 0
    ctrl._requested_item_ids.return_value = set()
    ctrl._release_abandoned_item_sources = AsyncMock()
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


async def _serve(ctrl: MagicMock, writes_before_drop: int | None) -> None:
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

    ctrl._mark_served_to_end.assert_called_once_with(QUEUE_ID, SESSION_ID, ITEM_ID)


async def test_an_item_stream_the_player_left_early_was_not_served_to_its_end() -> None:
    """A player that hung up got only part of the item."""
    ctrl = _controller(_queue_item())

    await _serve(ctrl, writes_before_drop=2)

    ctrl._mark_served_to_end.assert_not_called()


async def test_an_item_stream_whose_source_failed_was_not_served_to_its_end() -> None:
    """A source that failed ended the stream before the end of the item."""
    queue_item = _queue_item()
    assert queue_item.streamdetails is not None
    queue_item.streamdetails.stream_error = True
    ctrl = _controller(queue_item)

    await _serve(ctrl, writes_before_drop=None)

    ctrl._mark_served_to_end.assert_not_called()


def test_the_record_holds_the_items_of_the_latest_session() -> None:
    """What an earlier session served to its end says nothing about the session after it."""
    ctrl = cast("Any", StreamsController.__new__(StreamsController))
    ctrl._items_served_to_end = {}

    ctrl._mark_served_to_end(QUEUE_ID, "s1", "a")

    assert ctrl.served_to_end(QUEUE_ID, "s1", "a")
    assert not ctrl.served_to_end(QUEUE_ID, "s1", "b")
    assert not ctrl.served_to_end(QUEUE_ID, "s2", "a")
    assert not ctrl.served_to_end("other", "s1", "a")

    ctrl._mark_served_to_end(QUEUE_ID, "s2", "b")

    assert ctrl.served_to_end(QUEUE_ID, "s2", "b")
    assert not ctrl.served_to_end(QUEUE_ID, "s1", "a")


def _direct_controller() -> MagicMock:
    """Return a streams controller that hands the stream of an item to a player provider."""
    ctrl = MagicMock()
    ctrl._follow_single_item_stream = lambda *args, **kwargs: (
        StreamsController._follow_single_item_stream(ctrl, *args, **kwargs)
    )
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

    ctrl._mark_served_to_end.assert_called_once_with(QUEUE_ID, SESSION_ID, ITEM_ID)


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

    ctrl._mark_served_to_end.assert_not_called()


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

    ctrl._mark_served_to_end.assert_not_called()
