"""
Tests for the queue moving past an item that streamed to its end, for a player that asks for it again.

A radio item whose source ended went out to its player in full, and a player that opens its stream
again (Sonos reconnects to a stream url) would replay it over and over. The queue starts the item
after it instead, or stops the player when there is none, once, unless a command took it over.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import PlaybackState
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

QUEUE_ID = "q1"
SESSION_ID = "s1"


class _Rig:
    """A queue on a radio item that streamed to its end, with a podcast episode after it."""

    def __init__(self, with_next_item: bool = True) -> None:
        """
        Initialize the rig.

        :param with_next_item: Whether an item follows the radio item.
        """
        self.items = [
            QueueItem(queue_id=QUEUE_ID, queue_item_id="station", name="station", duration=None)
        ]
        if with_next_item:
            self.items.append(
                QueueItem(queue_id=QUEUE_ID, queue_item_id="episode", name="episode", duration=600)
            )
        self.queue = PlayerQueue(
            queue_id=QUEUE_ID,
            active=True,
            display_name="Q1",
            available=True,
            items=len(self.items),
        )
        self.queue.state = PlaybackState.PLAYING
        self.queue.current_index = 0
        self.queue.current_item = self.items[0]
        self.queue_data = PlayerQueueData(queue=self.queue, items=self.items, session_id=SESSION_ID)
        self.tasks: list[tuple[str, Coroutine[Any, Any, None]]] = []
        self.lock_held = False
        self.power_on_held_back = False
        # what a command that held the playback lock did before the move got it
        self.command_first: Callable[[], None] | None = None
        ctrl = self.ctrl = bare_queue_controller()
        ctrl._queue_data = {QUEUE_ID: self.queue_data}
        self.logger = ctrl.logger = MagicMock()
        ctrl.mass = MagicMock()
        ctrl.mass.create_task = Mock(
            side_effect=lambda coro, **kwargs: self.tasks.append((kwargs["task_id"], coro))
        )
        # what each action saw: whether it held the playback lock, and kept members switched off
        self.actions: list[tuple[str, bool, bool]] = []

        async def _play_index(_queue_id: str, _index: int) -> None:
            self.actions.append(("play_index", self.lock_held, self.power_on_held_back))
            # a play starts a session of its own
            self.queue_data.session_id = "s2"

        async def _stop(_queue_id: str) -> None:
            self.actions.append(("stop", self.lock_held, self.power_on_held_back))
            self.queue_data.session_id = None

        ctrl.play_index = AsyncMock(side_effect=_play_index)  # type: ignore[method-assign]
        ctrl._handle_stop = AsyncMock(side_effect=_stop)  # type: ignore[method-assign]
        ctrl.mark_ended = Mock()  # type: ignore[method-assign]

        @asynccontextmanager
        async def _playback_lock(_player_id: str) -> AsyncIterator[None]:
            if self.command_first is not None:
                self.command_first()
            self.lock_held = True
            yield
            self.lock_held = False

        ctrl.mass.players.get_group_and_player_lock = _playback_lock
        power_on = ctrl.mass.players.without_member_power_on.return_value
        power_on.__enter__.side_effect = lambda: setattr(self, "power_on_held_back", True)
        power_on.__exit__.side_effect = lambda *_args: setattr(self, "power_on_held_back", False)

    def ask_again(self, session_id: str = SESSION_ID, queue_item_id: str = "station") -> None:
        """
        Report that the player asked again for the stream of an item that streamed to its end.

        :param session_id: The session of the request.
        :param queue_item_id: The item the request is for.
        """
        self.ctrl.move_past_ended_item(QUEUE_ID, session_id, queue_item_id)

    async def run_tasks(self) -> None:
        """Run the scheduled moves, one after the other."""
        while self.tasks:
            _task_id, coro = self.tasks.pop(0)
            await coro


async def test_the_queue_plays_the_item_after_the_one_that_ended() -> None:
    """The next item starts, under the playback lock, without powering on group members."""
    rig = _Rig()

    rig.ask_again()
    await rig.run_tasks()

    rig.ctrl.play_index.assert_awaited_once_with(QUEUE_ID, 1)  # type: ignore[attr-defined]
    assert rig.actions == [("play_index", True, True)]
    rig.logger.info.assert_called_once()


async def test_without_a_next_item_the_player_stops_and_the_queue_stays_on_the_item() -> None:
    """The queue keeps the station as its current item and does not end, so it can play again."""
    rig = _Rig(with_next_item=False)

    rig.ask_again()
    await rig.run_tasks()

    rig.ctrl._handle_stop.assert_awaited_once_with(QUEUE_ID)  # type: ignore[attr-defined]
    assert rig.actions == [("stop", True, False)]
    rig.ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]
    rig.ctrl.mark_ended.assert_not_called()  # type: ignore[attr-defined]
    assert rig.queue.current_item is rig.items[0]


async def test_requests_that_come_in_together_move_the_queue_once() -> None:
    """The two requests a Sonos opens share one move, and a later one finds the next session."""
    rig = _Rig()

    rig.ask_again()
    rig.ask_again()

    assert len({task_id for task_id, _coro in rig.tasks}) == 1
    # also when both ran, the second finds the session the first started
    await rig.run_tasks()
    rig.ctrl.play_index.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "condition",
    [
        "another_session",
        "no_session",
        "halted_by_command",
        "pending_step",
        "another_item",
        "no_current_item",
        "unknown_queue",
    ],
)
async def test_a_queue_that_moved_on_or_was_taken_over_is_left_alone(condition: str) -> None:
    """Only the current session moves on, while it plays the item and no command holds it."""
    rig = _Rig()
    session_id = SESSION_ID
    queue_id = QUEUE_ID
    if condition == "another_session":
        session_id = "s0"
    elif condition == "no_session":
        # stopped
        rig.queue_data.session_id = None
    elif condition == "halted_by_command":
        rig.queue_data.halted_by_command = True
    elif condition == "pending_step":
        # a next or previous waits out its debounce, or a start did not play yet
        rig.queue_data.transitioning = True
    elif condition == "another_item":
        rig.queue.current_index = 1
        rig.queue.current_item = rig.items[1]
    elif condition == "no_current_item":
        rig.queue.current_item = None
    else:
        queue_id = "gone"

    rig.ctrl.move_past_ended_item(queue_id, session_id, "station")
    await rig.run_tasks()

    assert rig.actions == []


@pytest.mark.parametrize("command", ["stop", "next", "pause"])
async def test_a_command_that_held_the_lock_goes_first(command: str) -> None:
    """A stop, step or pause that the move waited for keeps the queue as that command left it."""
    rig = _Rig()

    def _command() -> None:
        if command == "stop":
            rig.queue_data.halted_by_command = True
            rig.queue_data.session_id = None
        elif command == "next":
            rig.queue.current_index = 1
            rig.queue.current_item = rig.items[1]
            rig.queue_data.session_id = "s2"
        else:
            rig.queue_data.halted_by_command = True

    rig.command_first = _command

    rig.ask_again()
    await rig.run_tasks()

    assert rig.actions == []
