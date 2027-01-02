"""Tests for the position in the current item that the player of a queue reports itself."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from music_assistant_models.enums import PlaybackState
from music_assistant_models.player import PlayerMedia
from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData, ReportedPosition
from tests.common import bare_queue_controller

QUEUE_ID = "queue-1"


def _protocol(elapsed_time: float | None, **fields: Any) -> Mock:
    """Return a protocol that plays the second item of the queue and reported the given time."""
    defaults: dict[str, Any] = {
        "playback_state": PlaybackState.PLAYING,
        "elapsed_time": elapsed_time,
        # a quarter of a second ago
        "corrected_elapsed_time": None if elapsed_time is None else elapsed_time + 0.25,
        "current_media": PlayerMedia(uri="x", source_id=QUEUE_ID, queue_item_id="b"),
    }
    protocol = Mock(**{**defaults, **fields})
    protocol.resolve_output_protocol.return_value = protocol
    return protocol


def _controller(
    protocol: Mock | None, *, flow_mode: bool = False, speed: float = 1.0, start: int = 0
) -> PlayerQueuesController:
    """
    Return a controller whose queue plays its second item on a player with the given protocol.

    :param protocol: The protocol the player renders with.
    :param flow_mode: Whether the queue plays as one stream, of which the first 100 seconds are
        the first item.
    :param speed: The speed the second item is played at.
    :param start: The position in the second item its play started at.
    """
    items = [QueueItem(QUEUE_ID, item_id, item_id, duration=300) for item_id in ("a", "b")]
    items[1].extra_attributes["playback_speed"] = speed
    items[1].streamdetails = Mock(seek_position=start)
    queues = bare_queue_controller()
    queues.mass = MagicMock()
    player = Mock(extra_data={})
    player.resolve_output_protocol.return_value = protocol
    queues.mass.players.get_player.return_value = player
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="Queue",
        available=True,
        items=2,
        state=PlaybackState.PLAYING,
        flow_mode=flow_mode,
        current_index=1,
        current_item=items[1],
    )
    queue_data = PlayerQueueData(queue=queue, items=items, session_id="session")
    if flow_mode:
        queue_data.flow_mode_stream_log = [
            PlayLogEntry("a", seconds_streamed=100, seek_position=0),
            PlayLogEntry("b", seek_position=start),
        ]
    queues._queue_data = {QUEUE_ID: queue_data}
    return queues


@pytest.mark.parametrize("flow_mode", [False, True])
@pytest.mark.parametrize(
    ("heard", "speed", "expected"),
    [
        (12.5, 1.0, ReportedPosition(42.75, 0)),
        # somewhere from 12 up to 13 seconds
        (12.0, 1.0, ReportedPosition(42.75, 0.5)),
        # the player counts the seconds on the clock, the item those of its audio
        (12.5, 2.0, ReportedPosition(55.5, 0)),
        (12.0, 2.0, ReportedPosition(55.5, 1)),
    ],
)
def test_where_a_player_is_in_the_item(
    heard: float, speed: float, expected: ReportedPosition, flow_mode: bool
) -> None:
    """The time of the player counts from where the play of the item started in its stream."""
    protocol = _protocol(heard + 100 if flow_mode else heard)
    queues = _controller(protocol, flow_mode=flow_mode, speed=speed, start=30)
    assert queues.reported_position(QUEUE_ID) == pytest.approx(expected)


def test_a_group_is_where_its_leader_is() -> None:
    """A group passes on what its leader published, which can be up to a second off."""
    group = _protocol(20.5)
    group.resolve_output_protocol.return_value = _protocol(19.5)
    assert _controller(group).reported_position(QUEUE_ID) == ReportedPosition(19.75, 0)


@pytest.mark.parametrize("flow_mode", [False, True])
@pytest.mark.parametrize(
    "protocol",
    [
        None,
        _protocol(None),
        # what it is set to when it is asked to play
        _protocol(0),
        _protocol(112.5, playback_state=PlaybackState.IDLE),
        # the end of the item before
        _protocol(99.5, current_media=PlayerMedia(uri="x", source_id=QUEUE_ID, queue_item_id="a")),
    ],
)
def test_a_player_that_does_not_tell_where_it_is_in_the_item(
    protocol: Mock | None, flow_mode: bool
) -> None:
    """Only a position in the item that plays counts."""
    assert _controller(protocol, flow_mode=flow_mode).reported_position(QUEUE_ID) is None


@pytest.mark.parametrize("flow_mode", [False, True])
def test_nothing_counts_while_the_player_plays_something_else(flow_mode: bool) -> None:
    """The reports of a player that still has to start the item, or announces, are not about it."""
    queues = _controller(_protocol(112.5), flow_mode=flow_mode)
    queue_data = queues._queue_data[QUEUE_ID]
    player = queues.mass.players.get_player(QUEUE_ID)
    assert player is not None
    assert queues.reported_position(QUEUE_ID) is not None
    queue_data.transitioning = True
    assert queues.reported_position(QUEUE_ID) is None
    queue_data.transitioning = False
    player.extra_data[ATTR_ANNOUNCEMENT_IN_PROGRESS] = True
    assert queues.reported_position(QUEUE_ID) is None
    player.extra_data.clear()
    queue_data.queue.state = PlaybackState.PAUSED
    assert queues.reported_position(QUEUE_ID) is None


def test_a_flow_stream_ends_with_its_session() -> None:
    """Without a session, what the player reports is no position in the stream of the queue."""
    queues = _controller(_protocol(112.5), flow_mode=True)
    queues._queue_data[QUEUE_ID].session_id = None
    assert queues.reported_position(QUEUE_ID) is None


def test_asking_leaves_the_queue_where_it_is() -> None:
    """The queue keeps its own position and the entry of its stream that it counts as playing."""
    queues = _controller(_protocol(112.5), flow_mode=True)
    queue_data = queues._queue_data[QUEUE_ID]
    queue = queue_data.queue
    queue.elapsed_time = 13.0
    assert queues.reported_position(QUEUE_ID) == ReportedPosition(12.75, 0)
    assert queue.elapsed_time == 13.0
    assert queue_data.flow_log_entry_playing is None
