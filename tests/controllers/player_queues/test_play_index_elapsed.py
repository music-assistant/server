"""Tests that ``play_index`` resets the queue's elapsed clock with the item switch."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import SleepTimerMode
from music_assistant_models.errors import InvalidCommand, MediaNotFoundError
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import (
    PlayerQueueData,
    QueueStep,
    SleepTimerTarget,
)
from music_assistant.controllers.streams.errors import RadioStreamRefusedError
from music_assistant.models.music_provider import (
    MusicProvider,
    ProviderStreamLimitError,
    ProviderSubscriptionError,
)
from tests.common import bare_queue_controller

QUEUE_ID = "q1"
STALE_ELAPSED = 43_217.7


def _controller_with_stale_queue() -> tuple[
    PlayerQueuesController, PlayerQueue, list[tuple[str | None, float]]
]:
    """Build a bare controller mid-way through item "old", recording signal_update states."""
    ctrl = bare_queue_controller()
    queue = PlayerQueue(queue_id=QUEUE_ID, active=True, display_name="Q1", available=True, items=2)
    items = [
        QueueItem(queue_id=QUEUE_ID, queue_item_id="old", name="old", duration=50_000),
        QueueItem(queue_id=QUEUE_ID, queue_item_id="new", name="new", duration=279),
    ]
    queue.current_index = 0
    queue.current_item = items[0]
    queue.elapsed_time = STALE_ELAPSED
    queue.elapsed_time_last_updated = time.time() - 900
    queue_data = PlayerQueueData(queue=queue)
    queue_data.items = items
    ctrl._queue_data = {QUEUE_ID: queue_data}

    signals: list[tuple[str | None, float]] = []

    def _record_signal(_queue_id: str, items_changed: bool = False) -> None:  # noqa: ARG001
        item = queue.current_item
        signals.append((item.queue_item_id if item else None, queue.elapsed_time))

    ctrl.signal_update = Mock(side_effect=_record_signal)  # type: ignore[method-assign]
    ctrl._check_player_permission = Mock()  # type: ignore[method-assign]
    ctrl._set_transitioning = Mock()  # type: ignore[method-assign]
    ctrl._load_item = AsyncMock()  # type: ignore[method-assign]
    ctrl._get_next_index = Mock(return_value=None)  # type: ignore[method-assign]
    ctrl.player_media_from_queue_item = AsyncMock()  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.offline_by_power_control = False
    # the queue's player is not in a group
    ctrl.mass.players.get_playback_owner = Mock(side_effect=lambda player: player)
    ctrl.mass.players.play_media = AsyncMock()
    ctrl.logger = MagicMock()  # the retry-fallback path logs a warning
    return ctrl, queue, signals


async def test_play_index_resets_elapsed_with_item_switch() -> None:
    """Starting a new item zeroes elapsed_time, freshens its timestamp and takes its speed."""
    ctrl, queue, signals = _controller_with_stale_queue()
    queue.playback_speed = 2.0
    before = time.time()

    await ctrl.play_index(QUEUE_ID, 1)

    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "new"
    assert queue.elapsed_time == 0
    assert queue.elapsed_time_last_updated >= before
    assert queue.playback_speed == 1.0
    # no signaled state may pair the new item with the previous item's elapsed
    assert all(elapsed == 0 for item_id, elapsed in signals if item_id == "new"), signals


async def test_play_index_sets_elapsed_to_seek_position() -> None:
    """A seeked start (resume, audiobook resume point) anchors elapsed at the seek."""
    ctrl, queue, signals = _controller_with_stale_queue()

    await ctrl.play_index(QUEUE_ID, 1, seek_position=30)

    assert queue.elapsed_time == 30
    assert all(elapsed == 30 for item_id, elapsed in signals if item_id == "new"), signals


async def test_play_index_moves_the_sleep_timer_stop_to_the_new_item() -> None:
    """A user switch moves the point a sleep timer stops at to the end of the new item."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    queue_data = ctrl._queue_data[QUEUE_ID]
    queue_data.sleep_timer_target = SleepTimerTarget(SleepTimerMode.END_OF_ITEM, "old", 50_000)

    await ctrl.play_index(QUEUE_ID, 1)

    assert queue_data.sleep_timer_target == SleepTimerTarget(SleepTimerMode.END_OF_ITEM, "new", 279)


async def test_play_index_drops_a_step_that_has_not_played_yet() -> None:
    """An item that starts to play takes the place of a next or a previous that still waits."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    ctrl._queue_data[QUEUE_ID].step = QueueStep.WAITING

    await ctrl._play_index(QUEUE_ID, 1, None, fade_in=False)

    # the second for which the step holds its item back, and its move once that waits
    step = f"queue_play_index_{QUEUE_ID}"
    ctrl.mass.cancel_timer.assert_any_call(step)  # type: ignore[attr-defined]
    ctrl.mass.cancel_task.assert_any_call(step)  # type: ignore[attr-defined]


async def test_seek_publishes_target_before_restarting_stream() -> None:
    """A seek publishes its target before play_index starts rebuilding the stream."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    events: list[tuple[str, float]] = []
    before = time.time()

    def _record_signal(_queue_id: str, items_changed: bool = False) -> None:  # noqa: ARG001
        events.append(("signal", queue.elapsed_time))

    async def _record_restart(*_args: object, **_kwargs: object) -> None:
        events.append(("restart", queue.elapsed_time))

    ctrl.signal_update = Mock(side_effect=_record_signal)  # type: ignore[method-assign]
    play_index = AsyncMock(side_effect=_record_restart)
    ctrl._play_index = play_index  # type: ignore[method-assign]

    await ctrl.seek(QUEUE_ID, 30)

    play_index.assert_awaited_once_with(QUEUE_ID, 0, 30, fade_in=False)
    # the play action's own bookkeeping updates around the seek carry whatever the queue
    # holds at that moment; the seek target itself must go out before the stream restarts
    assert events.index(("signal", 30)) < events.index(("restart", 30))
    assert queue.elapsed_time == 30
    assert queue.elapsed_time_last_updated >= before


@pytest.mark.parametrize(
    ("seek_to_start", "expected_position"),
    [(True, 0), (False, 1680)],
)
async def test_seek_to_start_skips_resume_point(
    seek_to_start: bool, expected_position: int
) -> None:
    """Seeking to 0 starts the item at 0, a plain start still picks up its resume point."""
    ctrl, queue, _signals = _controller_with_stale_queue()
    ctrl._get_resume_position = AsyncMock(return_value=1680)  # type: ignore[method-assign]

    if seek_to_start:
        await ctrl.seek(QUEUE_ID, 0)
    else:
        await ctrl.play_index(QUEUE_ID, 0)

    assert ctrl._load_item.await_args.kwargs["seek_position"] == expected_position  # type: ignore[attr-defined]
    assert queue.elapsed_time == expected_position


async def test_play_index_retry_fallback_discards_failed_items_seek_position() -> None:
    """Falling back to another item after a load failure zeroes elapsed_time, not seek_position."""
    ctrl, queue, signals = _controller_with_stale_queue()
    fallback_item = QueueItem(
        queue_id=QUEUE_ID, queue_item_id="fallback", name="fallback", duration=200
    )
    ctrl._queue_data[QUEUE_ID].items.append(fallback_item)
    ctrl._load_item = AsyncMock(side_effect=[MediaNotFoundError("unplayable"), None])  # type: ignore[method-assign]
    ctrl._get_next_index = Mock(return_value=2)  # type: ignore[method-assign]

    await ctrl.play_index(QUEUE_ID, 1, seek_position=45)

    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "fallback"
    assert queue.elapsed_time == 0
    assert all(elapsed == 0 for item_id, elapsed in signals if item_id == "fallback"), signals


async def test_seek_past_duration_still_raises() -> None:
    """The absolute seek keeps rejecting out-of-range positions (relative skip clamps instead)."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(InvalidCommand, match="outside of duration range") as error:
        await ctrl.seek(QUEUE_ID, 50_001)
    assert error.value.translation_key == "seek_past_end"
    assert error.value.translation_args == ["old"]


async def test_play_index_stops_and_reports_a_source_capacity_failure() -> None:
    """Exhausted source capacity stops the queue instead of skipping to another item."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    queue_item = ctrl._queue_data[QUEUE_ID].items[1]
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = 1
    provider.name = "Limited"
    provider.instance_id = "limited--1"
    ctrl._load_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=ProviderStreamLimitError(provider, 15)
    )
    # another item is available, so a skip would otherwise be attempted
    ctrl._get_next_index = Mock(return_value=0)  # type: ignore[method-assign]
    ctrl.stop = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(ProviderStreamLimitError):
        await ctrl.play_index(QUEUE_ID, 1)

    assert queue_item.available
    assert ctrl._load_item.await_count == 1
    ctrl.stop.assert_awaited_once_with(QUEUE_ID)


@pytest.mark.asyncio
async def test_play_index_reports_subscription_error_without_skipping() -> None:
    """An account error reaches the caller without making the track unavailable."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    queue_item = ctrl._queue_data[QUEUE_ID].items[1]
    error = ProviderSubscriptionError("Check your subscription")
    ctrl._load_item = AsyncMock(side_effect=error)  # type: ignore[method-assign]
    ctrl._get_next_index = Mock(return_value=0)  # type: ignore[method-assign]
    ctrl.stop = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(ProviderSubscriptionError) as exc:
        await ctrl.play_index(QUEUE_ID, 1)

    assert exc.value is error
    assert queue_item.available
    ctrl._load_item.assert_awaited_once()
    ctrl.stop.assert_awaited_once_with(QUEUE_ID)


@pytest.mark.asyncio
async def test_play_index_stops_and_reports_a_full_radio_station() -> None:
    """A full radio station stops the queue and reaches the user instead of a skip."""
    ctrl, _queue, _signals = _controller_with_stale_queue()
    queue_item = ctrl._queue_data[QUEUE_ID].items[1]
    ctrl._load_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=RadioStreamRefusedError(
            "http://radio.example.com/stream", "403 Too many clients connected"
        )
    )
    # another item is available, so a skip would otherwise be attempted
    ctrl._get_next_index = Mock(return_value=0)  # type: ignore[method-assign]
    ctrl.stop = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(RadioStreamRefusedError):
        await ctrl.play_index(QUEUE_ID, 1)

    assert queue_item.available
    assert ctrl._load_item.await_count == 1
    ctrl.stop.assert_awaited_once_with(QUEUE_ID)
