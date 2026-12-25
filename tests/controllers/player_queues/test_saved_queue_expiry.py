"""
Tests for how long the saved state and items of a queue are kept.

A queue whose content never changes (a speaker that plays the same station every day) must
come back after a restart, also when its rows were last written long ago.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.media_items import ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues.constants import (
    CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    CACHE_CATEGORY_PLAYER_QUEUE_STATE,
    QUEUE_CACHE_EXPIRATION,
    QUEUE_CACHE_SAVE_DELAY,
)
from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.queue_ids import derived_queue_id
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller, bind_queue_id_for_registration

if TYPE_CHECKING:
    from music_assistant.controllers.cache import CacheController
    from music_assistant.mass import MusicAssistant

PLAYER_ID = "p1"
# the queue id of a player without a stored config
QUEUE_ID = derived_queue_id(PLAYER_ID)
DAY = 86400


def _saved_queue() -> PlayerQueueData:
    """Build the data of a queue with two tracks, the second one current."""
    items = []
    for index in (1, 2):
        track_id = f"track_{index}"
        item = QueueItem(
            queue_id=QUEUE_ID, queue_item_id=f"item_{index}", name=track_id, duration=180
        )
        item.media_item = Track(
            item_id=track_id,
            provider="test",
            name=track_id,
            duration=180,
            provider_mappings={
                ProviderMapping(item_id=track_id, provider_domain="test", provider_instance="test")
            },
        )
        items.append(item)
    return PlayerQueueData(
        queue=PlayerQueue(
            queue_id=QUEUE_ID,
            active=False,
            display_name="Player A",
            available=True,
            items=len(items),
            current_index=1,
        ),
        items=items,
    )


def _controller(
    cache: Any,
) -> tuple[PlayerQueuesController, Any, list[tuple[Any, tuple[Any, ...]]]]:
    """
    Build a bare controller on the given cache, its player, and the list its scheduled calls land in.

    :param cache: The cache controller (or a stand-in) the queues are saved in.
    """
    ctrl = bare_queue_controller()
    ctrl.mass = MagicMock()
    ctrl.mass.cache = cache
    ctrl.logger = MagicMock()
    ctrl._queue_data = {}
    ctrl._resolve_default_toggles = MagicMock()  # type: ignore[method-assign]
    ctrl.on_player_update = MagicMock()  # type: ignore[method-assign]
    player = SimpleNamespace(player_id=PLAYER_ID, name="Player A", available=True)
    ctrl.mass.players.get_player = MagicMock(return_value=player)
    bind_queue_id_for_registration(ctrl, PLAYER_ID)
    scheduled: list[tuple[Any, tuple[Any, ...]]] = []
    ctrl.mass.call_later.side_effect = lambda _delay, target, *args, **_kwargs: scheduled.append(
        (target, args)
    )
    return ctrl, player, scheduled


async def test_both_saved_rows_are_kept_for_years() -> None:
    """The state and the items of a queue are written with the long expiration."""
    cache = MagicMock(set=AsyncMock())
    ctrl, _player, _scheduled = _controller(cache)
    queue_data = _saved_queue()
    queue_data.items_cache_dirty = True
    ctrl._queue_data[QUEUE_ID] = queue_data

    await ctrl._save_queue_to_cache(QUEUE_ID)

    written = {
        call.kwargs["category"]: (call.kwargs.get("expiration"), call.kwargs["persistent"])
        for call in cache.set.await_args_list
    }
    assert written == {
        CACHE_CATEGORY_PLAYER_QUEUE_STATE: (QUEUE_CACHE_EXPIRATION, True),
        CACHE_CATEGORY_PLAYER_QUEUE_ITEMS: (QUEUE_CACHE_EXPIRATION, True),
    }


async def test_a_restored_queue_is_saved_again() -> None:
    """Registering a player with a saved queue schedules a write of its state and items."""
    saved = _saved_queue()
    cache = MagicMock(get=AsyncMock(side_effect=[saved.to_cache(), saved.items_to_cache()]))
    ctrl, player, scheduled = _controller(cache)

    await ctrl.on_player_register(player)

    assert scheduled == [(ctrl._save_queue_to_cache, (QUEUE_ID,))]
    cast("MagicMock", ctrl.mass).call_later.assert_called_once_with(
        QUEUE_CACHE_SAVE_DELAY,
        ctrl._save_queue_to_cache,
        QUEUE_ID,
        task_id=f"save_queue_cache_{QUEUE_ID}",
    )
    assert ctrl._queue_data[QUEUE_ID].items_cache_dirty is True


@pytest.mark.parametrize(
    "cache_get",
    [AsyncMock(return_value=None), AsyncMock(side_effect=OSError("database error"))],
    ids=["nothing_saved", "lookup_fails"],
)
async def test_a_queue_that_was_not_restored_is_not_saved_at_registration(
    cache_get: AsyncMock,
) -> None:
    """A fresh queue does not overwrite saved rows that could not be read."""
    ctrl, player, scheduled = _controller(MagicMock(get=cache_get))

    await ctrl.on_player_register(player)

    assert scheduled == []
    assert ctrl._queue_data[QUEUE_ID].items_cache_dirty is False


async def test_an_unchanged_queue_survives_the_cache_cleanup_after_30_days(
    mass_minimal: MusicAssistant,
) -> None:
    """A queue saved with the cache's default expiration still comes back a month later."""
    cache: CacheController = mass_minimal.cache
    await cache._setup_database()
    saved = _saved_queue()
    for category, data in (
        (CACHE_CATEGORY_PLAYER_QUEUE_STATE, saved.to_cache()),
        (CACHE_CATEGORY_PLAYER_QUEUE_ITEMS, saved.items_to_cache()),
    ):
        await cache.set(
            key=QUEUE_ID,
            data=data,
            provider=PlayerQueuesController.domain,
            category=category,
            persistent=True,
        )
    ctrl, player, scheduled = _controller(cache)
    await ctrl.on_player_register(player)
    for target, args in scheduled:
        await target(*args)

    with patch("music_assistant.controllers.cache.controller.time") as clock:
        clock.time.return_value = time.time() + 31 * DAY
        await cache.auto_cleanup()
        state = await cache.get(
            key=QUEUE_ID,
            provider=PlayerQueuesController.domain,
            category=CACHE_CATEGORY_PLAYER_QUEUE_STATE,
        )
        items = await cache.get(
            key=QUEUE_ID,
            provider=PlayerQueuesController.domain,
            category=CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
        )

    assert state is not None
    restored = PlayerQueueData.from_cache(state, items or [])
    assert [item.queue_item_id for item in restored.items] == ["item_1", "item_2"]
