"""
Tests for when the saved rows of a queue are written.

The state row is written when what it saves changed, not when only the playback progress moved;
the items row only when the items changed.
"""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.controllers.player_queues.constants import (
    CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    CACHE_CATEGORY_PLAYER_QUEUE_STATE,
)
from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller
from tests.controllers.player_queues.saved_queue_rows import ITEMS_2_11, STATE_CURRENT

QUEUE_ID = "p1"


async def test_an_unchanged_queue_is_not_written_again() -> None:
    """A save with nothing changed since the last one writes no row."""
    ctrl, cache_set = await _saved_controller()

    await ctrl._save_queue_to_cache(QUEUE_ID)

    assert _written(cache_set) == {}


async def test_playback_progress_alone_does_not_write_the_state() -> None:
    """The elapsed time and playback speed moving on is no reason to write the state."""
    ctrl, cache_set = await _saved_controller()
    queue = ctrl._queue_data[QUEUE_ID].queue
    queue.elapsed_time += 30
    queue.elapsed_time_last_updated += 30
    queue.playback_speed = 2.0
    ctrl.signal_update(QUEUE_ID)

    await ctrl._save_queue_to_cache(QUEUE_ID)

    assert _written(cache_set) == {}


async def test_a_settings_change_writes_only_the_state() -> None:
    """A changed setting writes the state row with it, and leaves the items row alone."""
    ctrl, cache_set = await _saved_controller()
    queue_data = ctrl._queue_data[QUEUE_ID]
    queue_data.queue.shuffle_enabled = False
    ctrl.signal_update(QUEUE_ID)

    await ctrl._save_queue_to_cache(QUEUE_ID)

    written = _written(cache_set)
    assert list(written) == [CACHE_CATEGORY_PLAYER_QUEUE_STATE]
    assert written[CACHE_CATEGORY_PLAYER_QUEUE_STATE]["queue"]["shuffle_enabled"] is False


@pytest.mark.parametrize(
    ("key", "value", "written_value"),
    [
        pytest.param("play_next_item_ids", {"item_1"}, ["item_1"], id="play next picks"),
        pytest.param("fade_ordered_until", "item_1", "item_1", id="fade order"),
    ],
)
async def test_a_changed_pick_or_fade_order_writes_only_the_state(
    key: str, value: Any, written_value: Any
) -> None:
    """A changed play next pick or Smart Fades batch end writes the state row with it."""
    ctrl, cache_set = await _saved_controller()
    setattr(ctrl._queue_data[QUEUE_ID], key, value)
    ctrl.signal_update(QUEUE_ID)

    await ctrl._save_queue_to_cache(QUEUE_ID)

    written = _written(cache_set)
    assert list(written) == [CACHE_CATEGORY_PLAYER_QUEUE_STATE]
    assert written[CACHE_CATEGORY_PLAYER_QUEUE_STATE][key] == written_value


async def test_an_items_change_writes_the_items_once() -> None:
    """Changed items write the items row, and the next save does not write them again."""
    ctrl, cache_set = await _saved_controller()
    queue_data = ctrl._queue_data[QUEUE_ID]
    queue_data.items.reverse()
    ctrl.signal_update(QUEUE_ID, items_changed=True)

    await ctrl._save_queue_to_cache(QUEUE_ID)
    written = _written(cache_set)
    await ctrl._save_queue_to_cache(QUEUE_ID)

    assert list(written) == [CACHE_CATEGORY_PLAYER_QUEUE_ITEMS]
    assert [item["queue_item_id"] for item in written[CACHE_CATEGORY_PLAYER_QUEUE_ITEMS]] == [
        "item_2",
        "item_1",
    ]
    assert _written(cache_set) == {}


async def test_a_failed_write_is_tried_again_at_the_next_save() -> None:
    """A row that failed to write is still written at the next save."""
    ctrl, cache_set = await _saved_controller()
    queue_data = ctrl._queue_data[QUEUE_ID]
    queue_data.queue.shuffle_enabled = False
    ctrl.signal_update(QUEUE_ID, items_changed=True)
    cache_set.side_effect = OSError("database is locked")
    await ctrl._save_queue_to_cache(QUEUE_ID)
    cache_set.reset_mock(side_effect=True)

    await ctrl._save_queue_to_cache(QUEUE_ID)

    assert set(_written(cache_set)) == {
        CACHE_CATEGORY_PLAYER_QUEUE_STATE,
        CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    }


async def _saved_controller() -> tuple[PlayerQueuesController, AsyncMock]:
    """Build a bare controller with a restored queue whose rows were just saved."""
    ctrl = bare_queue_controller()
    ctrl.mass = MagicMock()
    ctrl.mass.cache.set = AsyncMock()
    ctrl.logger = MagicMock()
    ctrl.is_smart_shuffle_active = MagicMock(return_value=False)  # type: ignore[method-assign]
    queue_data = PlayerQueueData.from_cache(copy.deepcopy(STATE_CURRENT), copy.deepcopy(ITEMS_2_11))
    queue_data.items_cache_dirty = True
    ctrl._queue_data = {QUEUE_ID: queue_data}
    await ctrl._save_queue_to_cache(QUEUE_ID)
    assert set(_written(ctrl.mass.cache.set)) == {
        CACHE_CATEGORY_PLAYER_QUEUE_STATE,
        CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    }
    return ctrl, ctrl.mass.cache.set


def _written(cache_set: AsyncMock) -> dict[int, Any]:
    """Return the data written since the last call, by row category, and forget the writes."""
    written = {call.kwargs["category"]: call.kwargs["data"] for call in cache_set.await_args_list}
    cache_set.reset_mock()
    return written
