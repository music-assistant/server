"""Tests that a seek in a track a player holds as a file goes to the player's own seek."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.errors import PlayerCommandFailed, PlayerUnavailableError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import CompareState
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.kept_streams import SeekProbe

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

QUEUE_ID = "q1"
ITEM_ID = "item1"


def _controller(
    *,
    seek_position: float = 0,
    state: PlaybackState = PlaybackState.PLAYING,
    media_type: MediaType = MediaType.TRACK,
) -> tuple[PlayerQueuesController, PlayerQueue, MagicMock]:
    """
    Build a bare controller whose queue plays a track that went out to its player as a file.

    :param seek_position: The position the playback of the track started at.
    :param state: The state of the queue and of the protocol that renders it.
    :param media_type: The type of item in the queue.
    :return: The controller, its queue and the protocol that renders the queue.
    """
    ctrl = PlayerQueuesController.__new__(PlayerQueuesController)
    queue = PlayerQueue(
        queue_id=QUEUE_ID, active=True, display_name="Q1", available=True, items=1, state=state
    )
    queue_item = QueueItem(queue_id=QUEUE_ID, queue_item_id=ITEM_ID, name="Track", duration=240)
    queue_item.streamdetails = StreamDetails(
        provider="local--1",
        item_id="track",
        audio_format=AudioFormat(),
        media_type=media_type,
        duration=240,
        seek_position=seek_position,
    )
    queue.current_index = 0
    queue.current_item = queue_item
    queue.elapsed_time = 100
    queue_data = PlayerQueueData(queue=queue, items=[queue_item], session_id="s1")
    queue_data.prev_state = CompareState(
        queue_id=QUEUE_ID,
        state=state,
        current_item_id=ITEM_ID,
        next_item_id=None,
        current_item=queue_item,
        elapsed_time=100,
        last_playing_elapsed_time=100,
        stream_title=None,
        codec_type=None,
        output_player_ids=None,
    )
    ctrl._queue_data = {QUEUE_ID: queue_data}

    protocol = MagicMock(protocol_id="output", playback_state=state, can_seek_in_file=True)
    protocol.audiobook_seek_timeouts = (0.01, 0.01)
    protocol.seek = AsyncMock()
    # the queue's player renders through the protocol a group of it resolves to
    group_protocol = MagicMock()
    group_protocol.resolve_output_protocol.return_value = protocol
    queue_player = MagicMock(offline_by_power_control=False)
    queue_player.resolve_output_protocol.return_value = group_protocol

    ctrl.mass = MagicMock()
    ctrl.logger = MagicMock()
    ctrl.mass.players.get_player.return_value = queue_player
    ctrl.mass.players.get_playback_owner = Mock(side_effect=lambda player: player)
    ctrl.mass.streams.sent_in_parts = Mock(return_value=True)
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl._check_player_permission = Mock()  # type: ignore[method-assign]
    ctrl._parse_player_current_item_id = Mock(return_value=ITEM_ID)  # type: ignore[method-assign]
    ctrl._repin_sleep_timer = Mock()  # type: ignore[method-assign]
    ctrl._play_index = AsyncMock()  # type: ignore[method-assign]
    return ctrl, queue, protocol


async def test_a_seek_in_a_file_goes_to_the_player() -> None:
    """The player seeks in the file it holds: no new playback, the target is shown at once."""
    ctrl, queue, protocol = _controller()
    before = time.time()

    await ctrl.seek(QUEUE_ID, 150)

    protocol.seek.assert_awaited_once_with(150)
    ctrl.mass.streams.watch_seek.assert_not_called()  # type: ignore[attr-defined]
    ctrl._play_index.assert_not_awaited()  # type: ignore[attr-defined]
    assert queue.elapsed_time == 150
    assert queue.elapsed_time_last_updated >= before
    prev_state = ctrl._queue_data[QUEUE_ID].prev_state
    assert prev_state is not None
    assert prev_state["last_playing_elapsed_time"] == 150
    ctrl._repin_sleep_timer.assert_called_once_with(QUEUE_ID)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("seek_position", "target", "position_in_file"),
    [(60, 150, 90), (60, 60, 0), (60.6, 150, 90)],
)
async def test_a_seek_goes_to_the_position_in_a_file_that_starts_later(
    seek_position: float, target: int, position_in_file: int
) -> None:
    """A file that starts at the whole second its playback started at is sought from there."""
    ctrl, queue, protocol = _controller(seek_position=seek_position)
    queue.resume_pos = 30

    await ctrl.seek(QUEUE_ID, target)

    protocol.seek.assert_awaited_once_with(position_in_file)
    # a queue that plays parks its resume position at its next pause
    assert queue.resume_pos == 30


@pytest.mark.parametrize("media_type", [MediaType.TRACK, MediaType.AUDIOBOOK])
async def test_a_paused_player_seeks_in_its_file_and_stays_paused(media_type: MediaType) -> None:
    """A paused player seeks by itself, and a later resume of the queue goes on from there."""
    ctrl, queue, protocol = _controller(state=PlaybackState.PAUSED, media_type=media_type)
    queue.resume_pos = 100

    await ctrl.seek(QUEUE_ID, 30)

    protocol.seek.assert_awaited_once_with(30)
    protocol.play.assert_not_called()
    ctrl.mass.streams.watch_seek.assert_not_called()  # type: ignore[attr-defined]
    ctrl._play_index.assert_not_awaited()  # type: ignore[attr-defined]
    assert queue.resume_pos == 30


async def test_audiobook_seek_without_protocol_verification() -> None:
    """A normal player gets its original seek, without a timer or automatic restart."""
    ctrl, _, protocol = _controller(media_type=MediaType.AUDIOBOOK)
    protocol.audiobook_seek_timeouts = None
    await ctrl.seek(QUEUE_ID, 150)
    protocol.seek.assert_awaited_once_with(150)
    ctrl.mass.streams.watch_seek.assert_not_called()  # type: ignore[attr-defined]
    ctrl._play_index.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "outcome", ["buffered", "delivered", "paced", "no_request", "no_audio", "refused"]
)
async def test_seek_in_a_playing_audiobook(outcome: str) -> None:
    """A seek needs a successful transfer only when the player needs new audio."""
    ctrl, queue, protocol = _controller(media_type=MediaType.AUDIOBOOK, seek_position=60)
    probe = SeekProbe(9)
    watch = ctrl.mass.streams.watch_seek
    watch.return_value.__enter__.return_value = None if outcome == "buffered" else probe  # type: ignore[attr-defined]

    async def seek(_position: int) -> None:
        if outcome == "refused":
            raise PlayerCommandFailed("Seek failed")
        if outcome in ("delivered", "no_audio", "paced"):
            probe.delivery_deferred = outcome == "paced"
            probe.requested.set()
        if outcome == "delivered":
            probe.delivered.set()

    protocol.seek.side_effect = seek
    async with asyncio.TaskGroup() as tasks:
        ctrl.mass.create_task.side_effect = lambda coro, **_: tasks.create_task(coro)  # type: ignore[attr-defined]
        await ctrl.seek(QUEUE_ID, 150)

    watch.assert_called_once_with("output", "s1", queue.current_item, 150)  # type: ignore[attr-defined]
    protocol.seek.assert_awaited_once_with(90)
    if outcome in ("buffered", "delivered", "paced"):
        ctrl._play_index.assert_not_awaited()  # type: ignore[attr-defined]
        assert ctrl._queue_data[QUEUE_ID].seek_retry is None
    else:
        ctrl._play_index.assert_awaited_once_with(QUEUE_ID, 0, 150, fade_in=False)  # type: ignore[attr-defined]
        if outcome != "no_request":
            assert ctrl._queue_data[QUEUE_ID].seek_retry is None
            return
        await ctrl.seek(QUEUE_ID, 170)
        protocol.seek.assert_awaited_once()
        ctrl._play_index.assert_awaited_with(QUEUE_ID, 0, 170, fade_in=False)  # type: ignore[attr-defined]


async def test_new_seek_cancels_pending_verification(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second seek releases the previous probe without restarting playback."""
    ctrl, _, protocol = _controller(media_type=MediaType.AUDIOBOOK)
    monkeypatch.setattr(ctrl.mass, "create_task", mass_minimal.create_task)
    monkeypatch.setattr(ctrl.mass, "cancel_task", mass_minimal.cancel_task)
    protocol.audiobook_seek_timeouts = (60, 60)
    watch = ctrl.mass.streams.watch_seek
    watch.return_value.__enter__.return_value = SeekProbe(9)  # type: ignore[attr-defined]
    await ctrl.seek(QUEUE_ID, 150)
    pending = mass_minimal.get_task(f"verify_seek_{QUEUE_ID}")
    assert pending is not None
    assert not pending.done()

    protocol.audiobook_seek_timeouts = None
    await ctrl.seek(QUEUE_ID, 170)
    with pytest.raises(asyncio.CancelledError):
        await pending

    watch.return_value.__exit__.assert_called_once()  # type: ignore[attr-defined]
    ctrl._play_index.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize("change", ["session", "pause", "paused_player", "output"])
@pytest.mark.parametrize("error", [PlayerCommandFailed, PlayerUnavailableError])
async def test_failed_seek_does_not_restart_displaced_playback(
    change: str, error: type[PlayerCommandFailed | PlayerUnavailableError]
) -> None:
    """A late failure must not restart an item on a different session or player."""
    ctrl, queue, protocol = _controller(media_type=MediaType.AUDIOBOOK)

    async def seek(_position: int) -> None:
        if change == "session":
            ctrl._queue_data[QUEUE_ID].session_id = "s2"
        elif change == "pause":
            queue.state = PlaybackState.PAUSED
        elif change == "paused_player":
            protocol.playback_state = PlaybackState.PAUSED
        else:
            _no_protocol(ctrl, protocol)
        raise error("Seek failed")

    protocol.seek.side_effect = seek
    with pytest.raises(error, match="Seek failed"):
        await ctrl.seek(QUEUE_ID, 150)

    ctrl._play_index.assert_not_awaited()  # type: ignore[attr-defined]
    assert ctrl._queue_data[QUEUE_ID].seek_retry is None


@pytest.mark.parametrize("previous", [("other", 60), ("output", -1)])
async def test_seek_retries_on_another_output_or_after_cooldown(previous: tuple[str, int]) -> None:
    """A player does not permanently lose native seeks after a missing request."""
    ctrl, _, protocol = _controller(media_type=MediaType.AUDIOBOOK)
    ctrl._queue_data[QUEUE_ID].seek_retry = (previous[0], time.monotonic() + previous[1])
    ctrl.mass.streams.watch_seek.return_value.__enter__.return_value = None  # type: ignore[attr-defined]

    await ctrl.seek(QUEUE_ID, 30)

    protocol.seek.assert_awaited_once_with(30)
    ctrl._play_index.assert_not_awaited()  # type: ignore[attr-defined]


def _not_sent_in_parts(ctrl: PlayerQueuesController, _protocol: MagicMock) -> None:
    ctrl.mass.streams.sent_in_parts.return_value = False  # type: ignore[attr-defined]


def _plays_another_item(ctrl: PlayerQueuesController, _protocol: MagicMock) -> None:
    ctrl._parse_player_current_item_id.return_value = "item0"  # type: ignore[attr-defined]


def _transitioning(ctrl: PlayerQueuesController, _protocol: MagicMock) -> None:
    ctrl._queue_data[QUEUE_ID].transitioning = True


def _cannot_seek(_ctrl: PlayerQueuesController, protocol: MagicMock) -> None:
    protocol.can_seek_in_file = False


def _stopped(_ctrl: PlayerQueuesController, protocol: MagicMock) -> None:
    # a player that stopped for its pause holds nothing to seek in
    protocol.playback_state = PlaybackState.IDLE


def _no_protocol(ctrl: PlayerQueuesController, _protocol: MagicMock) -> None:
    ctrl.mass.players.get_player.return_value.resolve_output_protocol.return_value = None  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("change", "seek_position"),
    [
        (_not_sent_in_parts, 0),
        (_plays_another_item, 0),
        (_transitioning, 0),
        (_cannot_seek, 0),
        (_stopped, 0),
        (_no_protocol, 0),
        # the file holds the track from where its playback started, after the target
        (None, 160),
    ],
)
async def test_a_seek_the_player_cannot_make_in_its_file_starts_a_new_playback(
    change: Callable[[PlayerQueuesController, MagicMock], None] | None, seek_position: int
) -> None:
    """Any other seek starts a new playback of the track at the target."""
    ctrl, queue, protocol = _controller(seek_position=seek_position)
    if change is not None:
        change(ctrl, protocol)

    await ctrl.seek(QUEUE_ID, 150)

    protocol.seek.assert_not_awaited()
    ctrl._play_index.assert_awaited_once_with(QUEUE_ID, 0, 150, fade_in=False)  # type: ignore[attr-defined]
    assert queue.elapsed_time == 150


def test_a_new_playback_of_the_track_drops_the_position_played_before() -> None:
    """A new playback of the current track at a position replaces the one it played up to."""
    ctrl, queue, _protocol = _controller()
    queue_data = ctrl._queue_data[QUEUE_ID]
    assert queue.current_item is not None

    ctrl._make_start_item_current(QUEUE_ID, queue_data, 0, queue.current_item, 30)

    assert queue_data.prev_state is not None
    assert queue_data.prev_state["last_playing_elapsed_time"] == 30
