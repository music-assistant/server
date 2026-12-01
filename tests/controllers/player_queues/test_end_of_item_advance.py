"""
Tests for the queue starting the next item on a player that stopped at the end of one.

A player whose protocol asks for it, and that stood still at the end of the item it played while a
next one is pending, gets the next item from the queue after a short wait. Anything else that makes
a player stop is left alone.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    RepeatMode,
    StreamType,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine

    from music_assistant.controllers.player_queues.helpers import CompareState

QUEUE_ID = "q1"
SESSION_ID = "s1"
DELAY = 5


class _Rig:
    """A queue that played its first item to the end on a player that went idle."""

    def __init__(self, *, delay: float | None = DELAY) -> None:
        """
        Initialize the rig.

        :param delay: What the protocol of the player asks for, see `end_of_item_advance_delay`.
        """
        self.items = [
            QueueItem(queue_id=QUEUE_ID, queue_item_id="first", name="first", duration=200),
            QueueItem(queue_id=QUEUE_ID, queue_item_id="second", name="second", duration=200),
        ]
        self.queue = PlayerQueue(
            queue_id=QUEUE_ID, active=True, display_name="Q1", available=True, items=2
        )
        self.queue.state = PlaybackState.IDLE
        self.queue.current_index = 0
        self.queue.current_item = self.items[0]
        self.queue.next_item = self.items[1]
        self.queue_data = PlayerQueueData(
            queue=self.queue,
            items=self.items,
            session_id=SESSION_ID,
            started_session_id=SESSION_ID,
            played_session_id=SESSION_ID,
        )
        self.tasks: list[Coroutine[Any, Any, None]] = []
        ctrl = self.ctrl = PlayerQueuesController.__new__(PlayerQueuesController)
        ctrl._queue_data = {QUEUE_ID: self.queue_data}
        self.logger = ctrl.logger = MagicMock()
        ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
        ctrl.mass = MagicMock()
        ctrl.mass.create_task = Mock(side_effect=lambda coro, **_kwargs: self.tasks.append(coro))
        self.served_to_end = ctrl.mass.streams.served_to_end = Mock(return_value=True)
        self.player = MagicMock(offline_by_power_control=False, synced_to=None, active_group=None)
        self.player.resolve_output_protocol.return_value.end_of_item_advance_delay = delay
        ctrl.mass.players.get_player = Mock(return_value=self.player)

        @asynccontextmanager
        async def _free_lock(_player_id: str) -> AsyncIterator[None]:
            yield

        ctrl.mass.players.get_group_and_player_lock = _free_lock

    def stop(
        self,
        *,
        state: PlaybackState = PlaybackState.PLAYING,
        position: int = 199,
        item: QueueItem | None = None,
    ) -> None:
        """
        Report that the player went idle.

        :param state: What the queue was before.
        :param position: The last position the player reported while it played.
        :param item: The item it played, the first one by default.
        """
        item = item or self.items[0]
        prev_state = {
            "state": state,
            "current_item_id": item.queue_item_id,
            "current_item": item,
            "last_playing_elapsed_time": position,
        }
        self.ctrl._handle_end_of_queue(
            self.queue,
            cast("CompareState", prev_state),
            cast("CompareState", {"state": PlaybackState.IDLE}),
        )

    async def wait(self) -> AsyncMock:
        """Let the scheduled advance run its wait, and return the sleep it waited with."""
        assert len(self.tasks) == 1
        with patch("asyncio.sleep", new=AsyncMock()) as sleep:
            await self.tasks.pop()
        return sleep


def _streamdetails(media_type: MediaType, duration: int | None = None) -> StreamDetails:
    """Return stream details of the given media type and length."""
    return StreamDetails(
        provider="test",
        item_id="x",
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        media_type=media_type,
        stream_type=StreamType.HTTP,
        path="http://example.com/x",
        duration=duration,
    )


async def test_a_player_that_stopped_at_the_end_of_an_item_gets_the_next_one() -> None:
    """The queue waits for the player to play on by itself, then starts the next item on it."""
    rig = _Rig()

    rig.stop()
    sleep = await rig.wait()

    sleep.assert_awaited_once_with(DELAY)
    rig.served_to_end.assert_called_once_with(QUEUE_ID, SESSION_ID, "first")
    rig.ctrl.play_index.assert_awaited_once_with(QUEUE_ID, 1)  # type: ignore[attr-defined]
    rig.logger.info.assert_called_once()


async def test_repeat_one_plays_the_item_again() -> None:
    """The next item is the one the queue plays next, which repeat can make the same one."""
    rig = _Rig()
    rig.queue.repeat_mode = RepeatMode.ONE
    rig.queue.next_item = rig.items[0]

    rig.stop()
    await rig.wait()

    rig.ctrl.play_index.assert_awaited_once_with(QUEUE_ID, 0)  # type: ignore[attr-defined]


def test_a_player_whose_protocol_does_not_ask_for_it_is_left_alone() -> None:
    """Without the protocol asking for it, the queue keeps its hands off the player."""
    rig = _Rig(delay=None)

    rig.stop()

    assert rig.tasks == []


def test_a_pause_is_not_the_end_of_an_item() -> None:
    """A paused player that went idle did not run out of the item."""
    rig = _Rig()

    rig.stop(state=PlaybackState.PAUSED)

    assert rig.tasks == []


def test_a_stop_by_command_is_not_the_end_of_an_item() -> None:
    """A pause or a stop sent to the player keeps the queue where it is."""
    rig = _Rig()
    rig.queue_data.halted_by_command = True

    rig.stop()

    assert rig.tasks == []


@pytest.mark.parametrize("command", ["stop", "pause"])
async def test_a_command_while_waiting_keeps_the_queue_where_it_is(command: str) -> None:
    """A stop (which ends the session of an idle queue) or a halt during the wait wins."""
    rig = _Rig()
    rig.stop()

    if command == "stop":
        rig.queue_data.session_id = None
    else:
        rig.queue_data.halted_by_command = True
    await rig.wait()

    rig.ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]


async def test_a_play_started_meanwhile_is_left_alone() -> None:
    """A play that started since the item played owns the queue, also while it waits."""
    rig = _Rig()
    rig.queue_data.session_id = rig.queue_data.started_session_id = "s2"

    rig.stop()

    assert rig.tasks == []

    rig = _Rig()
    rig.stop()
    rig.queue_data.session_id = rig.queue_data.started_session_id = "s2"
    await rig.wait()

    rig.ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]


async def test_another_source_on_the_player_is_left_alone() -> None:
    """A player another source or app took over did not stop at the end of the item."""
    rig = _Rig()
    rig.queue.active = False

    rig.stop()

    assert rig.tasks == []

    rig = _Rig()
    rig.stop()
    rig.queue.active = False
    await rig.wait()

    rig.ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize("media_type", [MediaType.RADIO, MediaType.AUDIO_SOURCE])
def test_an_item_without_an_end_is_left_alone(media_type: MediaType) -> None:
    """A radio station or a live source that stopped did not reach an end."""
    rig = _Rig()
    rig.items[0].streamdetails = _streamdetails(media_type)

    rig.stop()

    assert rig.tasks == []


def test_a_flow_stream_is_left_alone() -> None:
    """A queue in flow mode plays as one stream, which has no item ends of its own."""
    rig = _Rig()
    rig.queue.flow_mode = True

    rig.stop()

    assert rig.tasks == []


@pytest.mark.parametrize("membership", ["synced_to", "active_group"])
def test_a_group_member_is_left_alone(membership: str) -> None:
    """A member of a group plays the queue of that group, not its own."""
    rig = _Rig()
    setattr(rig.player, membership, "leader")

    rig.stop()

    assert rig.tasks == []


async def test_a_switched_off_player_is_left_alone() -> None:
    """A player that was switched off is not switched on again to play on."""
    rig = _Rig()
    rig.player.offline_by_power_control = True

    rig.stop()

    assert rig.tasks == []

    rig = _Rig()
    rig.stop()
    rig.player.offline_by_power_control = True
    await rig.wait()

    rig.ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize("plays_index", [1, 0])
async def test_a_player_that_plays_on_by_itself_is_left_alone(plays_index: int) -> None:
    """A player that plays again within the wait, the next item or any other, keeps playing."""
    rig = _Rig()
    rig.stop()

    rig.queue.state = PlaybackState.PLAYING
    rig.queue.current_index = plays_index
    rig.queue.current_item = rig.items[plays_index]
    await rig.wait()

    rig.ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]


async def test_the_queue_moves_on_from_an_item_only_once() -> None:
    """Another idle report on the item that ended does not start the next item again."""
    rig = _Rig()

    async def _play_index(_queue_id: str, _index: int) -> None:
        # what a play does: a new session, of which the player reports nothing yet
        rig.queue_data.session_id = rig.queue_data.started_session_id = "s2"

    rig.ctrl.play_index = AsyncMock(side_effect=_play_index)  # type: ignore[method-assign]
    rig.stop()
    await rig.wait()

    rig.stop()

    assert rig.tasks == []
    rig.ctrl.play_index.assert_awaited_once()


def test_an_item_whose_audio_did_not_all_go_out_did_not_end() -> None:
    """A player that stopped before it got all of the item's audio stopped short of its end."""
    rig = _Rig()
    rig.served_to_end.return_value = False

    rig.stop()

    assert rig.tasks == []


def test_a_player_that_stopped_well_before_the_end_with_all_audio_in_hand_did_not_end() -> None:
    """All of the audio went out ahead of playback, so the position tells where the player was."""
    rig = _Rig()

    rig.stop(position=120)

    assert rig.tasks == []


async def test_an_item_without_a_length_ends_where_its_audio_ran_out() -> None:
    """Without a length, the audio that all went out is what tells the item ended."""
    rig = _Rig()
    rig.items[0].duration = 0

    rig.stop(position=37)
    await rig.wait()

    rig.ctrl.play_index.assert_awaited_once_with(QUEUE_ID, 1)  # type: ignore[attr-defined]


async def test_the_measured_length_counts_over_the_listed_one() -> None:
    """An item that is shorter than its listing ends at the length its stream measured."""
    rig = _Rig()
    # listed as 200 seconds, while its audio turned out to be 191 seconds long
    rig.items[0].streamdetails = _streamdetails(MediaType.TRACK, duration=191)

    rig.stop(position=190)
    await rig.wait()

    rig.ctrl.play_index.assert_awaited_once_with(QUEUE_ID, 1)  # type: ignore[attr-defined]
