"""
Tests for the enqueue-option handling in the player-queues controller.

These exercise ``QueueLoaderMixin._enqueue_with_option`` against a bare controller
instance, mirroring ``test_user_initiated_plays``. The real ``load`` and
``update_items`` run so the insert position is verified end-to-end; only the
side-effecting ``play_index`` and ``signal_update`` are stubbed out.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, QueueOption
from music_assistant_models.media_items import (
    Album,
    ItemMapping,
    MediaItemType,
    Podcast,
    ProviderMapping,
    Radio,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller


def _controller() -> PlayerQueuesController:
    """Create a bare controller instance with the noisy ``signal_update`` stubbed out."""
    ctrl = bare_queue_controller()
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.fake_paused = False
    return ctrl


def _items(queue_id: str, names: list[str]) -> list[QueueItem]:
    """Build a list of simple queue items with the given names."""
    return [
        QueueItem(queue_id=queue_id, queue_item_id=name, name=name, duration=60) for name in names
    ]


def _track(item_id: str) -> Track:
    """Build a playable Track on the 'test' provider (mirrors the managed-pool test helper)."""
    return Track(
        item_id=item_id,
        provider="test",
        name=f"Track {item_id}",
        duration=60,
        artists=UniqueList(
            [ItemMapping(item_id="a", provider="test", name="A", media_type=MediaType.ARTIST)]
        ),
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _album(item_id: str) -> Album:
    """Build an Album on the 'test' provider (a container source, kept in the wire `sources`)."""
    return Album(
        item_id=item_id,
        provider="test",
        name=f"Album {item_id}",
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _podcast(item_id: str) -> Podcast:
    """Build a Podcast on the 'test' provider (a container source, kept in the wire `sources`)."""
    return Podcast(
        item_id=item_id,
        provider="test",
        name=f"Podcast {item_id}",
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _radio(item_id: str, *, is_dynamic: bool = False, is_endless: bool = True) -> Radio:
    """Build a Radio on the 'test' provider (a live stream by default, omitted from `sources`)."""
    return Radio(
        item_id=item_id,
        provider="test",
        name=f"Radio {item_id}",
        is_dynamic=is_dynamic,
        is_endless=is_endless,
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


async def test_play_on_idle_queue_starts_at_first_item() -> None:
    """PLAY with multiple items onto an idle/empty queue plays the first item, not the second."""
    ctrl = _controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    items = _items("q1", ["a", "b", "c"])

    await ctrl._enqueue_with_option("q1", items, QueueOption.PLAY)

    # the items are loaded from the very start and playback begins at the first one
    assert ctrl._queue_data["q1"].items[0] is items[0]
    assert len(ctrl._queue_data["q1"].items) == 3
    play_index.assert_awaited_once_with("q1", 0)


async def test_play_on_active_queue_inserts_after_current() -> None:
    """PLAY on an active queue keeps inserting right after the current index and jumps to it."""
    ctrl = _controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    existing = _items("q1", ["e0", "e1", "e2"])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=2,
        index_in_buffer=2,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}
    new_items = _items("q1", ["n0", "n1"])

    await ctrl._enqueue_with_option("q1", new_items, QueueOption.PLAY)

    # inserted right after the current/buffered index (2) and playback jumps there
    assert ctrl._queue_data["q1"].items[3] is new_items[0]
    play_index.assert_awaited_once_with("q1", 3)


async def test_replace_next_on_active_queue_keeps_the_buffered_item() -> None:
    """REPLACE_NEXT leaves the track the player already fetched in place and replaces the rest."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    existing = _items("q1", ["e0", "e1", "e2", "e3", "e4"])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=2,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}
    new_items = _items("q1", ["n0", "n1"])

    await ctrl._enqueue_with_option("q1", new_items, QueueOption.REPLACE_NEXT)

    # the player plays e1 and has e2 fetched: both stay, the new items follow e2
    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == [
        "e0",
        "e1",
        "e2",
        "n0",
        "n1",
    ]
    ctrl.play_index.assert_not_awaited()


def _playing_shuffled_queue(ctrl: PlayerQueuesController, item_ids: list[str]) -> PlayerQueue:
    """
    Set up a playing queue with shuffle on, its first item playing, and a reversing shuffle.

    :param ctrl: The controller to set the queue up on.
    :param item_ids: The ids of the queue's items, in queue order.
    """
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    ctrl._smart_shuffle = Mock()
    ctrl._smart_shuffle.is_enabled = Mock(return_value=True)
    ctrl._smart_shuffle.arrange = AsyncMock(
        side_effect=lambda _queue, items, **_kw: list(items)[::-1],
    )
    existing = _items("q1", item_ids)
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=0,
        index_in_buffer=0,
        shuffle_enabled=True,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=existing)}
    return queue


async def test_next_under_shuffle_plays_the_batch_next_as_a_block() -> None:
    """NEXT with shuffle on puts the whole batch after the buffered index, in its own order."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    _playing_shuffled_queue(ctrl, ["e0", "e1", "e2"])

    await ctrl._enqueue_with_option("q1", _items("q1", ["n0", "n1"]), QueueOption.NEXT)

    # the rest of the queue keeps its order behind the batch
    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == [
        "e0",
        "n0",
        "n1",
        "e1",
        "e2",
    ]
    assert ctrl._queue_data["q1"].play_next_item_ids == {"n0", "n1"}
    ctrl.play_index.assert_not_awaited()


@pytest.mark.parametrize(
    ("pin_first", "expected_ids"),
    [
        (False, ["e0", "n2", "n1", "n0", "e1", "e2"]),
        (True, ["e0", "n0", "n2", "n1", "e1", "e2"]),
    ],
    ids=["whole batch", "start item first"],
)
async def test_next_with_a_requested_shuffle_shuffles_only_its_batch(
    pin_first: bool, expected_ids: list[str]
) -> None:
    """NEXT asked to shuffle shuffles its batch and leaves the rest of the queue behind it."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    _playing_shuffled_queue(ctrl, ["e0", "e1", "e2"])

    await ctrl._enqueue_with_option(
        "q1",
        _items("q1", ["n0", "n1", "n2"]),
        QueueOption.NEXT,
        pin_first=pin_first,
        requested_shuffle=True,
    )

    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == expected_ids
    assert ctrl._queue_data["q1"].play_next_item_ids == {"n0", "n1", "n2"}


@pytest.mark.parametrize(
    ("pin_first", "expected_ids"),
    [
        (False, ["e0", "n2", "n1", "n0", "e1", "e2"]),
        (True, ["e0", "n0", "n2", "n1", "e1", "e2"]),
    ],
    ids=["whole batch", "start item first"],
)
async def test_play_under_shuffle_keeps_the_upcoming_items_behind_the_new_ones(
    pin_first: bool, expected_ids: list[str]
) -> None:
    """PLAY with shuffle on shuffles only the new items and starts the first of them."""
    ctrl = _controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    _playing_shuffled_queue(ctrl, ["e0", "e1", "e2"])

    await ctrl._enqueue_with_option(
        "q1", _items("q1", ["n0", "n1", "n2"]), QueueOption.PLAY, pin_first=pin_first
    )

    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == expected_ids
    play_index.assert_awaited_once_with("q1", 1)


async def test_add_under_shuffle_mixes_in_behind_the_play_next_picks() -> None:
    """ADD with shuffle on leaves a play next batch in front and mixes in behind it."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    _playing_shuffled_queue(ctrl, ["e0", "e1", "e2"])
    await ctrl._enqueue_with_option("q1", _items("q1", ["n0", "n1"]), QueueOption.NEXT)

    await ctrl._enqueue_with_option("q1", _items("q1", ["a0"]), QueueOption.ADD)

    # the reversing shuffle only reaches the items behind the picks
    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == [
        "e0",
        "n0",
        "n1",
        "e2",
        "e1",
        "a0",
    ]
    assert ctrl._queue_data["q1"].play_next_item_ids == {"n0", "n1"}


async def test_add_under_shuffle_mixes_in_behind_the_play_next_picks_after_a_restart() -> None:
    """The play next picks a queue was saved with still keep an add's mix behind them."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    _playing_shuffled_queue(ctrl, ["e0", "e1", "e2"])
    await ctrl._enqueue_with_option("q1", _items("q1", ["n0", "n1"]), QueueOption.NEXT)
    saved = ctrl._queue_data["q1"]
    for item in saved.items:
        item.media_item = _track(item.queue_item_id)

    restored = PlayerQueueData.from_cache(saved.to_cache(), saved.items_to_cache())
    # the player plays the restored queue from where it was
    restored.queue.index_in_buffer = 0
    ctrl._queue_data = {"q1": restored}
    await ctrl._enqueue_with_option("q1", _items("q1", ["a0"]), QueueOption.ADD)

    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == [
        "e0",
        "n0",
        "n1",
        "e2",
        "e1",
        "a0",
    ]


async def test_turning_shuffle_on_forgets_the_play_next_picks() -> None:
    """Shuffling scatters a play next batch, so a later add mixes into the whole queue again."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    queue = _playing_shuffled_queue(ctrl, ["e0", "e1", "e2"])
    queue.shuffle_enabled = False
    await ctrl._enqueue_with_option("q1", _items("q1", ["n0", "n1"]), QueueOption.NEXT)

    await ctrl._apply_local_shuffle("q1", True)
    await ctrl._enqueue_with_option("q1", _items("q1", ["a0"]), QueueOption.ADD)

    assert not ctrl._queue_data["q1"].play_next_item_ids
    # each reversing shuffle reaches everything behind the item after the playing one
    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == [
        "e0",
        "e2",
        "n0",
        "n1",
        "e1",
        "a0",
    ]


async def test_next_shuffle_single_item_keeps_tail_order() -> None:
    """A single-item NEXT inserts at the buffered index+1 without re-arranging the tail."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    existing = _items("q1", ["e0", "e1", "e2"])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=0,
        index_in_buffer=0,
        shuffle_enabled=True,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}
    new_items = _items("q1", ["n0"])

    await ctrl._enqueue_with_option("q1", new_items, QueueOption.NEXT)

    # inserted right after the buffered index; the existing tail keeps its order (no reshuffle)
    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == ["e0", "n0", "e1", "e2"]
    ctrl.play_index.assert_not_awaited()


async def test_next_on_empty_queue_sets_current_index_without_playing() -> None:
    """NEXT onto an empty queue stages the items and points the current index at the first one."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    items = _items("q1", ["a", "b", "c"])

    await ctrl._enqueue_with_option("q1", items, QueueOption.NEXT)

    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == ["a", "b", "c"]
    assert queue.current_index == 0
    assert queue.current_item is items[0]
    ctrl.play_index.assert_not_awaited()


async def test_replace_next_on_empty_queue_sets_current_index_without_playing() -> None:
    """REPLACE_NEXT onto an empty queue stages the items and sets the current index."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    items = _items("q1", ["a", "b"])

    await ctrl._enqueue_with_option("q1", items, QueueOption.REPLACE_NEXT)

    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == ["a", "b"]
    assert queue.current_index == 0
    assert queue.current_item is items[0]
    ctrl.play_index.assert_not_awaited()


async def test_next_on_idle_queue_with_content_keeps_current_index() -> None:
    """NEXT on an idle queue that has content leaves the current index and inserts after it."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    existing = _items("q1", ["e0", "e1", "e2"])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.IDLE,
        current_index=1,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}
    new_items = _items("q1", ["n0"])

    await ctrl._enqueue_with_option("q1", new_items, QueueOption.NEXT)

    items = ctrl._queue_data["q1"].items
    # current index is untouched; the new item is inserted right after it
    assert queue.current_index == 1
    assert [item.queue_item_id for item in items] == ["e0", "e1", "n0", "e2"]
    ctrl.play_index.assert_not_awaited()


@pytest.mark.parametrize(
    ("existing_ids", "expected_ids"),
    [
        (["e0", "e1", "e2", "e3"], ["e0", "e1", "n0", "e2", "e3"]),
        (["e0", "e1", "e2"], ["e0", "e1", "e2", "n0"]),
    ],
    ids=["a track follows it", "it is the last track"],
)
async def test_next_takes_the_slot_of_a_replaceable_buffered_track_unless_it_is_the_last(
    existing_ids: list[str], expected_ids: list[str]
) -> None:
    """The player can only replace the buffered track with a track that follows it."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    existing = _items("q1", existing_ids)
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=2,
    )
    ctrl._queue_data = {
        "q1": PlayerQueueData(queue=queue, items=list(existing), next_item_replaceable=True)
    }

    await ctrl._enqueue_with_option("q1", _items("q1", ["n0"]), QueueOption.NEXT)

    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == expected_ids


def _dynamic_controller() -> PlayerQueuesController:
    """Build a bare controller wired to drive ``_enter_dynamic_mode`` with a stubbed managed pool."""
    ctrl = _controller()
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    ctrl.is_smart_shuffle_active = Mock(return_value=True)  # type: ignore[method-assign]
    ctrl._managed_pool = Mock()
    ctrl._managed_pool.fill = AsyncMock(
        return_value=[ResolvedItem(_track("p0")), ResolvedItem(_track("p1"))]
    )
    return ctrl


async def test_a_playlist_that_keeps_its_order_plays_unshuffled_until_a_source_is_added() -> None:
    """The batches of the only source play as given; adding a source mixes the queue again."""
    ctrl = _dynamic_controller()
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    queue_data = PlayerQueueData(queue=queue, source_items=[_album("ordered")])
    ctrl._queue_data = {"q1": queue_data}

    async def _fill(*_args: object, **_kwargs: object) -> list[ResolvedItem]:
        queue_data.keeps_order = True
        return [ResolvedItem(_track("p0")), ResolvedItem(_track("p1"))]

    pool = Mock()
    pool.fill = AsyncMock(side_effect=_fill)
    pool.blend = AsyncMock(return_value=[])
    ctrl._managed_pool = pool

    await ctrl._enter_dynamic_mode("q1", QueueOption.ADD)

    ordered_shuffle = queue.shuffle_enabled
    added = _album("added")
    queue_data.source_items.append(added)
    await ctrl._blend_into_tail("q1", [added])
    assert (ordered_shuffle, queue.shuffle_enabled, queue_data.keeps_order) == (False, True, False)


async def test_enter_dynamic_mode_hands_the_replacement_to_the_player() -> None:
    """
    The rebuilt pool reaches the player once the queue has settled.

    The rebuild publishes its items while the queue is still transitioning, which suppresses the
    hand-over, so it has to be repeated afterwards or the player keeps a track that is gone.
    """
    ctrl = _dynamic_controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    calls: list[str] = []
    ctrl.update_next_item_on_player = Mock(  # type: ignore[method-assign]
        side_effect=lambda *_a, **_kw: calls.append("notified")
    )
    original_set_transitioning = ctrl._set_transitioning

    def _spy(queue_id: str, value: bool) -> None:
        calls.append(f"transitioning={value}")
        original_set_transitioning(queue_id, value)

    ctrl._set_transitioning = _spy  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}

    await ctrl._enter_dynamic_mode("q1", QueueOption.ADD)

    assert calls[-2:] == ["transitioning=False", "notified"]


async def test_enter_dynamic_mode_hands_over_nothing_when_it_fails() -> None:
    """A rebuild that cannot start playback leaves the player alone rather than half-applying."""
    ctrl = _dynamic_controller()
    ctrl.play_index = AsyncMock(side_effect=RuntimeError("could not start"))  # type: ignore[method-assign]
    ctrl._enqueue_next_item = Mock()  # type: ignore[method-assign]
    ctrl._cleanup_queue_audio_data = AsyncMock()  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    queue_data = PlayerQueueData(queue=queue)
    ctrl._queue_data = {"q1": queue_data}
    items = [QueueItem.from_media_item("q1", _track(f"old{index}")) for index in range(3)]
    queue_data.items = items
    queue.items = len(items)
    queue.state = PlaybackState.PLAYING
    queue.current_index = 0
    queue.current_item = items[0]
    queue.index_in_buffer = 0

    with pytest.raises(RuntimeError):
        await ctrl._enter_dynamic_mode("q1", QueueOption.PLAY)

    assert not queue_data.transitioning
    ctrl._enqueue_next_item.assert_not_called()


async def test_enter_dynamic_mode_add_on_idle_does_not_start_playback() -> None:
    """ADD of a dynamic source onto an idle/empty queue stages the pool but does not start playing."""
    ctrl = _dynamic_controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}

    await ctrl._enter_dynamic_mode("q1", QueueOption.ADD)

    # the pool is loaded and the current item is set, but playback is not started
    items = ctrl._queue_data["q1"].items
    assert {item.media_item.item_id for item in items if item.media_item is not None} == {
        "p0",
        "p1",
    }
    assert queue.current_index == 0
    assert queue.current_item is not None
    play_index.assert_not_awaited()


async def test_enter_dynamic_mode_play_on_idle_starts_playback() -> None:
    """PLAY of a dynamic source onto an idle/empty queue starts playback on the rebuilt pool."""
    ctrl = _dynamic_controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}

    await ctrl._enter_dynamic_mode("q1", QueueOption.PLAY)

    assert len(ctrl._queue_data["q1"].items) == 2
    play_index.assert_awaited_once_with("q1", 0)


async def test_enter_dynamic_mode_add_on_active_keeps_current_and_rebuilds_tail() -> None:
    """ADD of a dynamic source onto a playing queue rebuilds the tail without interrupting it."""
    ctrl = _dynamic_controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    existing = _items("q1", ["e0", "e1", "e2"])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=1,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}

    await ctrl._enter_dynamic_mode("q1", QueueOption.ADD)

    items = ctrl._queue_data["q1"].items
    # the current track and history are kept; the finite tail behind it is replaced by the pool
    assert [item.queue_item_id for item in items[:2]] == ["e0", "e1"]
    assert {item.media_item.item_id for item in items[2:] if item.media_item is not None} == {
        "p0",
        "p1",
    }
    assert queue.current_index == 1
    play_index.assert_not_awaited()


async def test_enter_dynamic_mode_replaces_old_pool_tail_stays_bounded() -> None:
    """Re-building on an already-dynamic queue drops the whole old pool tail, keeping it bounded."""
    ctrl = _dynamic_controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    # current + buffered (e0, e1) followed by a large existing pool tail (o0..o9)
    existing = _items("q1", ["e0", "e1", *[f"o{i}" for i in range(10)]])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=1,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}

    await ctrl._enter_dynamic_mode("q1", QueueOption.ADD)

    items = ctrl._queue_data["q1"].items
    # old 10-track tail is dropped and replaced by the fresh bounded pool (2 + 2, not 2 + 10 + 2)
    assert [item.queue_item_id for item in items[:2]] == ["e0", "e1"]
    assert {item.media_item.item_id for item in items[2:] if item.media_item is not None} == {
        "p0",
        "p1",
    }
    assert len(items) == 4
    play_index.assert_not_awaited()


async def test_enter_dynamic_mode_rebuilds_from_buffer_index() -> None:
    """The rebuild keeps the already-buffered next track and only replaces what is behind it."""
    ctrl = _dynamic_controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    # current at 1, but the player has already buffered index 2, so it must be kept
    existing = _items("q1", ["e0", "e1", "e2", "o0", "o1"])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=2,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}

    await ctrl._enter_dynamic_mode("q1", QueueOption.ADD)

    items = ctrl._queue_data["q1"].items
    # kept through the buffered index (e0, e1, e2); everything after it rebuilt from the pool
    assert [item.queue_item_id for item in items[:3]] == ["e0", "e1", "e2"]
    assert {item.media_item.item_id for item in items[3:] if item.media_item is not None} == {
        "p0",
        "p1",
    }
    play_index.assert_not_awaited()


def test_store_sources_dedupes_wire_sources_keeps_internal_multiplicity() -> None:
    """The wire `sources` list is deduped per source; the server keeps every occurrence."""
    ctrl = _controller()
    ctrl._managed_pool = Mock()
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    a, b = _album("a"), _album("b")

    # "a" added twice (multiplicity 2), "b" once
    ctrl.store_sources(queue, [a, b, a])

    # server-side list keeps every occurrence (drives the managed-pool weighting)
    assert ctrl._queue_data["q1"].source_items == [a, b, a]
    # wire list clients see is deduped to the distinct sources, order preserved
    assert [mapping.uri for mapping in queue.sources] == [a.uri, b.uri]


def test_store_sources_keeps_only_container_types_on_wire() -> None:
    """Container sources reach the wire `sources`; individual items are omitted (kept server-side)."""
    ctrl = _controller()
    ctrl._managed_pool = Mock()
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    album, podcast = _album("al"), _podcast("po")
    track, radio = _track("t"), _radio("r")
    items: list[MediaItemType] = [album, track, podcast, radio]

    ctrl.store_sources(queue, items)

    # the full set (incl. the individual items) is retained server-side for pool weighting / seeds
    assert ctrl._queue_data["q1"].source_items == items
    # but only the container sources are shown to clients, in original order
    assert [mapping.uri for mapping in queue.sources] == [album.uri, podcast.uri]


def test_store_sources_keeps_a_dynamic_station_on_wire() -> None:
    """A dynamic station is a source the queue plays from, so clients get to show it."""
    ctrl = _controller()
    ctrl._managed_pool = Mock()
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    station = _radio("dyn", is_dynamic=True)
    live_stream = _radio("live")

    ctrl.store_sources(queue, [station, live_stream])

    assert [mapping.uri for mapping in queue.sources] == [station.uri]


def test_store_sources_keeps_a_finite_radio_on_wire() -> None:
    """A finite show is a source too: its wire uri is how the AI Radio DJ recognizes it."""
    ctrl = _controller()
    ctrl._managed_pool = Mock()
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    show = _radio("show", is_dynamic=False, is_endless=False)
    live_stream = _radio("live")

    ctrl.store_sources(queue, [show, live_stream])

    assert [mapping.uri for mapping in queue.sources] == [show.uri]


def _shuffled_queue(ctrl: PlayerQueuesController) -> PlayerQueue:
    """Set up an idle queue with shuffle on and a deterministic (reversing) shuffle."""
    ctrl._smart_shuffle = Mock()
    ctrl._smart_shuffle.is_enabled = Mock(return_value=True)
    ctrl._smart_shuffle.arrange = AsyncMock(
        side_effect=lambda _queue, items, **_kw: list(items)[::-1],
    )
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=0,
        shuffle_enabled=True,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    return queue


async def test_play_with_start_item_pins_chosen_track_under_shuffle() -> None:
    """PLAY from a chosen track keeps that track first when shuffle is on."""
    ctrl = _controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    _shuffled_queue(ctrl)
    items = _items("q1", ["chosen", "b", "c", "d"])

    await ctrl._enqueue_with_option("q1", items, QueueOption.PLAY, pin_first=True)

    queue_items = ctrl._queue_data["q1"].items
    # the track the user picked starts playing; the rest is shuffled behind it
    assert queue_items[0] is items[0]
    assert {item.queue_item_id for item in queue_items[1:]} == {"b", "c", "d"}
    play_index.assert_awaited_once_with("q1", 0)


async def test_replace_with_start_item_pins_chosen_track_under_shuffle() -> None:
    """REPLACE from a chosen track keeps that track first when shuffle is on."""
    ctrl = _controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    _shuffled_queue(ctrl)
    items = _items("q1", ["chosen", "b", "c", "d"])

    await ctrl._enqueue_with_option("q1", items, QueueOption.REPLACE, pin_first=True)

    queue_items = ctrl._queue_data["q1"].items
    assert queue_items[0] is items[0]
    assert {item.queue_item_id for item in queue_items[1:]} == {"b", "c", "d"}
    play_index.assert_awaited_once_with("q1", 0)


async def test_play_without_start_item_shuffles_the_whole_batch() -> None:
    """PLAY of a whole playlist under shuffle still randomises which track starts."""
    ctrl = _controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    _shuffled_queue(ctrl)
    items = _items("q1", ["a", "b", "c", "d"])

    await ctrl._enqueue_with_option("q1", items, QueueOption.PLAY)

    # nothing is pinned: the deterministic reversal moves the last item to the front
    assert ctrl._queue_data["q1"].items[0] is items[-1]
    play_index.assert_awaited_once_with("q1", 0)


async def test_play_with_start_item_keeps_order_when_shuffle_is_off() -> None:
    """With shuffle off, PLAY from a chosen track plays it and keeps the rest in order."""
    ctrl = _controller()
    play_index = AsyncMock()
    ctrl.play_index = play_index  # type: ignore[method-assign]
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    items = _items("q1", ["chosen", "b", "c"])

    await ctrl._enqueue_with_option("q1", items, QueueOption.PLAY, pin_first=True)

    assert [item.queue_item_id for item in ctrl._queue_data["q1"].items] == ["chosen", "b", "c"]
    play_index.assert_awaited_once_with("q1", 0)


async def test_add_with_shuffle_reorders_only_mutable_tail_and_passes_anchor() -> None:
    """ADD keeps the protected prefix fixed and only reshuffles the movable tail."""
    ctrl = _controller()
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    ctrl._smart_shuffle = Mock()
    ctrl._smart_shuffle.is_enabled = Mock(return_value=True)
    ctrl._smart_shuffle.arrange = AsyncMock(side_effect=lambda _queue, items, **_kw: list(items))
    existing = _items("q1", ["history", "current", "buffered", "protected", "tail1", "tail2"])
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(existing),
        state=PlaybackState.PLAYING,
        current_index=1,
        index_in_buffer=2,
        shuffle_enabled=True,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue, items=list(existing))}
    added = _items("q1", ["new"])

    await ctrl._enqueue_with_option("q1", added, QueueOption.ADD)

    call = ctrl._smart_shuffle.arrange.await_args
    assert call is not None
    assert call.kwargs["preceding_item"] is existing[3]
    assert [item.queue_item_id for item in call.args[1]] == ["new", "tail1", "tail2"]
    assert ctrl._queue_data["q1"].items[:4] == existing[:4]
