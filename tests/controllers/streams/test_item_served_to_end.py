"""Tests for the record of the queue items whose audio went out to a player in full."""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

from music_assistant.controllers.streams.controller import StreamsController
from tests.controllers.streams.test_content_length_cache import (
    ITEM_ID,
    QUEUE_ID,
    SESSION_ID,
    _controller,
    _queue_item,
    _serve,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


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
