"""
Tests for the order a queue goes back to when its shuffle is switched off.

Switching shuffle on records the order the queue is in, and switching it off puts the upcoming
items back in that order. Items that come in while the queue is shuffled get the place they would
have had without shuffle: a play next and a play go in front of what was still to play, an add
and a refill go behind everything. These drive the real ``play_media``, ``load``,
``transfer_queue`` and ``restore`` against a bare controller: resolution and playback are stubbed
and the shuffle is a fixed reordering.
"""

from __future__ import annotations

import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import MediaType, PlayerType, QueueOption
from music_assistant_models.media_items import ItemMapping, Playlist, ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

# the queue as the user loaded it, its first track playing
ORIGINAL = ["A", "B", "C", "D", "E", "F", "G", "H"]


def _track(item_id: str) -> Track:
    """Build a playable Track on the 'test' provider."""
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


def _playlist() -> Playlist:
    """Build the playlist a play command names; the stubbed resolver decides its tracks."""
    return Playlist(
        item_id="pl1",
        provider="test",
        name="Playlist pl1",
        provider_mappings={
            ProviderMapping(item_id="pl1", provider_domain="test", provider_instance="test")
        },
    )


def _scramble(items: list[QueueItem], _count: int) -> list[QueueItem]:
    """Stand in for the shuffle: every second item first, then the others."""
    return [*items[1::2], *items[0::2]]


@pytest.fixture
def ctrl(monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    Build a bare controller with the queues "q1" and "q2", whose shuffle is a fixed reordering.

    Starting playback is stubbed: the queue only moves onto the item it was asked to play.
    """
    monkeypatch.setattr(random, "sample", _scramble)
    controller = bare_queue_controller()
    controller.logger = Mock()
    controller.mass = MagicMock()
    controller.mass.players.get_player = Mock(
        return_value=Mock(
            extra_data={},
            offline_by_power_control=False,
            fake_paused=False,
            type=PlayerType.PLAYER,
            active_group=None,
            synced_to=None,
        )
    )
    lock = MagicMock()
    lock.__aenter__ = AsyncMock(return_value=None)
    lock.__aexit__ = AsyncMock(return_value=None)
    controller.mass.players.get_group_and_player_lock = Mock(return_value=lock)
    controller.mass.players.get_playback_locks = Mock(return_value=lock)
    controller.signal_update = Mock()  # type: ignore[method-assign]
    controller.on_player_update = Mock()  # type: ignore[method-assign]
    controller.get_config_value = Mock(return_value=QueueOption.REPLACE.value)  # type: ignore[method-assign]
    controller._managed_pool = Mock()
    controller._smart_shuffle = Mock()
    controller._smart_shuffle.is_enabled = Mock(return_value=False)
    controller._media_resolver = Mock()
    controller._queue_data = {
        queue_id: PlayerQueueData(
            queue=PlayerQueue(
                queue_id=queue_id, active=True, display_name=queue_id, available=True, items=0
            )
        )
        for queue_id in ("q1", "q2")
    }

    async def _play_index(queue_id: str, index: int | str, *_args: Any) -> None:
        queue = controller._queue_data[queue_id].queue
        queue.current_index = index if isinstance(index, int) else None
        queue.current_item = controller.get_item(queue_id, index)

    controller.play_index = AsyncMock(side_effect=_play_index)  # type: ignore[method-assign]
    return controller


async def _play_media(ctrl: Any, item_ids: list[str], option: QueueOption) -> None:
    """Run a play command on queue "q1" for a playlist that holds the given tracks."""
    ctrl._media_resolver._resolve_media_items = AsyncMock(
        return_value=[ResolvedItem(_track(item_id)) for item_id in item_ids]
    )
    await ctrl.play_media("q1", _playlist(), option)


async def _shuffled_queue(ctrl: Any) -> None:
    """Load the original queue, start its first track and switch shuffle on."""
    await _play_media(ctrl, ORIGINAL, QueueOption.REPLACE)
    await ctrl.set_shuffle("q1", True)
    # the shuffle did reorder the upcoming items, so the tests below have an order to restore
    assert _order(ctrl) != ORIGINAL
    assert sorted(_order(ctrl)) == ORIGINAL


def _order(ctrl: Any, queue_id: str = "q1") -> list[str]:
    """Return the track ids of the queue's items, in queue order."""
    return [item.media_item.item_id for item in ctrl._queue_data[queue_id].items]


def _set_items(ctrl: Any, numbered: list[tuple[str, int]], *, shuffle_enabled: bool) -> None:
    """Fill queue "q1" with tracks that carry the given order numbers, its first one playing."""
    items = []
    for item_id, sort_index in numbered:
        item = QueueItem.from_media_item("q1", _track(item_id))
        item.sort_index = sort_index
        items.append(item)
    queue_data = ctrl._queue_data["q1"]
    queue_data.items = items
    queue_data.queue.items = len(items)
    queue_data.queue.current_index = 0
    queue_data.queue.shuffle_enabled = shuffle_enabled


async def test_switching_shuffle_on_and_off_restores_the_order(ctrl: Any) -> None:
    """A queue that was only shuffled goes back to the order it was loaded in."""
    await _shuffled_queue(ctrl)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == ORIGINAL


async def test_repeated_shuffles_restore_the_order(ctrl: Any) -> None:
    """Shuffling a queue more than once does not wear out its original order."""
    await _shuffled_queue(ctrl)
    await ctrl.set_shuffle("q1", False)
    await ctrl.set_shuffle("q1", True)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == ORIGINAL


async def test_items_added_to_a_shuffled_queue_go_behind_the_original_order(ctrl: Any) -> None:
    """Shuffle off puts the first items back in their order, with the added ones behind them."""
    await _shuffled_queue(ctrl)
    await _play_media(ctrl, ["X", "Y"], QueueOption.ADD)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [*ORIGINAL, "X", "Y"]


async def test_a_second_add_goes_behind_the_first(ctrl: Any) -> None:
    """Every batch added to a shuffled queue goes behind the ones added before it."""
    await _shuffled_queue(ctrl)
    await _play_media(ctrl, ["X", "Y"], QueueOption.ADD)
    await _play_media(ctrl, ["V", "W"], QueueOption.ADD)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [*ORIGINAL, "X", "Y", "V", "W"]


async def test_play_next_on_a_shuffled_queue_stays_in_front(ctrl: Any) -> None:
    """What was picked to play next keeps playing next when shuffle goes off."""
    await _shuffled_queue(ctrl)
    await _play_media(ctrl, ["X", "Y"], QueueOption.NEXT)
    # play next puts its items right behind the playing one, as a block
    assert _order(ctrl)[:3] == ["A", "X", "Y"]

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == ["A", "X", "Y", *ORIGINAL[1:]]


async def test_a_second_play_next_goes_in_front_of_the_first(ctrl: Any) -> None:
    """A later play next plays before an earlier one, with shuffle on and after it went off."""
    await _shuffled_queue(ctrl)
    await _play_media(ctrl, ["X", "Y"], QueueOption.NEXT)
    await _play_media(ctrl, ["V", "W"], QueueOption.NEXT)
    assert _order(ctrl)[:5] == ["A", "V", "W", "X", "Y"]

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == ["A", "V", "W", "X", "Y", *ORIGINAL[1:]]


async def test_play_on_a_shuffled_queue_keeps_its_items_in_front(ctrl: Any) -> None:
    """The rest of what a play started stays in front of what was still to play before it."""
    await _shuffled_queue(ctrl)
    await _play_media(ctrl, ["X", "Y", "Z"], QueueOption.PLAY)
    # the first of the (shuffled) new items plays now, behind the item that played before
    playing = _order(ctrl)[1]
    assert _order(ctrl)[0] == "A"
    assert ctrl._queue_data["q1"].queue.current_index == 1

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [
        "A",
        playing,
        *(item_id for item_id in ("X", "Y", "Z") if item_id != playing),
        *ORIGINAL[1:],
    ]


async def test_replace_next_on_a_shuffled_queue_restores_the_order_it_was_given(ctrl: Any) -> None:
    """The items that replaced the upcoming ones go back to the order they were handed in."""
    await _shuffled_queue(ctrl)
    await _play_media(ctrl, ["X", "Y", "Z", "V", "W"], QueueOption.REPLACE_NEXT)
    assert _order(ctrl) != ["A", "X", "Y", "Z", "V", "W"]
    await _play_media(ctrl, ["K", "L"], QueueOption.ADD)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == ["A", "X", "Y", "Z", "V", "W", "K", "L"]


async def test_items_appended_to_a_shuffled_queue_go_behind_the_original_order(ctrl: Any) -> None:
    """Items appended as a refill or Autoplay does go behind the original order as well."""
    await _shuffled_queue(ctrl)
    queue_data = ctrl._queue_data["q1"]
    appended = [QueueItem.from_media_item("q1", _track(item_id)) for item_id in ("X", "Y")]
    await ctrl.load("q1", appended, insert_at_index=len(queue_data.items) + 1)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [*ORIGINAL, "X", "Y"]


async def test_an_unshuffled_queue_is_shuffled_from_the_order_it_is_in(ctrl: Any) -> None:
    """What changed the order of an unshuffled queue is part of the order shuffle off restores."""
    await _play_media(ctrl, ORIGINAL, QueueOption.REPLACE)
    await _play_media(ctrl, ["X"], QueueOption.NEXT)
    await _play_media(ctrl, ["Y"], QueueOption.ADD)
    ctrl.move_item("q1", ctrl._queue_data["q1"].items[-2].queue_item_id, -5)
    in_order = ["A", "X", "B", "H", "C", "D", "E", "F", "G", "Y"]
    assert _order(ctrl) == in_order
    await ctrl.set_shuffle("q1", True)
    assert _order(ctrl) != in_order

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == in_order


async def test_shuffle_on_records_the_order_whatever_numbers_the_items_carry(ctrl: Any) -> None:
    """An unshuffled queue saved with stale order numbers is shuffled from the order it is in."""
    # as a move in an unshuffled queue left them: D went up, its number did not
    in_order = [("A", 0), ("D", 3), ("B", 1), ("C", 2), ("E", 4), ("F", 5)]
    _set_items(ctrl, in_order, shuffle_enabled=False)
    await ctrl.set_shuffle("q1", True)
    assert _order(ctrl) != [item_id for item_id, _ in in_order]

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [item_id for item_id, _ in in_order]


async def test_a_queue_saved_shuffled_takes_new_items_by_its_saved_numbers(ctrl: Any) -> None:
    """The saved order numbers only have to compare, also when they have gaps and doubles."""
    _set_items(ctrl, [("A", 0), ("D", 21), ("B", 4), ("C", 4)], shuffle_enabled=True)
    await _play_media(ctrl, ["X"], QueueOption.NEXT)
    await _play_media(ctrl, ["K"], QueueOption.ADD)

    await ctrl.set_shuffle("q1", False)

    order = _order(ctrl)
    assert order[:2] == ["A", "X"]
    # the two with the same number stay together, in the order the queue had them in
    assert sorted(order[2:4]) == ["B", "C"]
    assert order[4:] == ["D", "K"]


async def test_what_played_stays_where_it_is(ctrl: Any) -> None:
    """Shuffle off sorts the upcoming items only: the played ones keep the order they played in."""
    await _shuffled_queue(ctrl)
    played = _order(ctrl)[:3]
    await ctrl.play_index("q1", 2)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [*played, *(item_id for item_id in ORIGINAL if item_id not in played)]
    assert played != ORIGINAL[:3]


async def test_a_move_in_a_shuffled_queue_is_undone_at_shuffle_off(ctrl: Any) -> None:
    """Moving an item while shuffle is on does not change the order shuffle off restores."""
    await _shuffled_queue(ctrl)
    shuffled = _order(ctrl)
    ctrl.move_item("q1", ctrl._queue_data["q1"].items[-1].queue_item_id, -4)
    assert _order(ctrl) != shuffled

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == ORIGINAL


async def test_an_item_with_its_neighbours_number_stays_next_to_it(ctrl: Any) -> None:
    """An item that shares the order number of its neighbour (an AI Radio clip) stays in front of it."""
    await _shuffled_queue(ctrl)
    items = list(ctrl._queue_data["q1"].items)
    announced_index = _order(ctrl).index("F")
    clip = QueueItem.from_media_item("q1", _track("J"))
    clip.sort_index = items[announced_index].sort_index
    items.insert(announced_index, clip)
    ctrl.update_items("q1", items)
    await _play_media(ctrl, ["X"], QueueOption.NEXT)

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == ["A", "X", "B", "C", "D", "E", "J", "F", "G", "H"]


async def test_a_transferred_queue_keeps_its_original_order(ctrl: Any) -> None:
    """A shuffled queue moves to another player as it is, and unshuffles there as it would here."""
    await _shuffled_queue(ctrl)
    shuffled = _order(ctrl)
    source_items = list(ctrl._queue_data["q1"].items)

    await ctrl.transfer_queue("q1", "q2", auto_play=False)

    # the player "q2" holds the queue "q1" now
    target_queue_id = ctrl.queue_id_for("q2")
    target_data = ctrl._queue_data[target_queue_id]
    assert target_queue_id == "q1"
    assert ctrl._queue_data[ctrl.queue_id_for("q1")].items == []
    assert target_data.items == source_items
    assert _order(ctrl, target_queue_id) == shuffled
    assert target_data.queue.items == len(source_items)
    assert target_data.queue.shuffle_enabled is True
    assert target_data.queue.current_index == 0

    await ctrl.set_shuffle(target_queue_id, False)

    assert _order(ctrl, target_queue_id) == ORIGINAL


async def test_a_restored_queue_keeps_its_original_order(ctrl: Any) -> None:
    """A snapshot of a shuffled queue comes back with the order shuffle off restores."""
    await _shuffled_queue(ctrl)
    await _play_media(ctrl, ["X", "Y"], QueueOption.ADD)
    shuffled = _order(ctrl)
    snapshot = ctrl.snapshot("q1")
    ctrl.clear("q1")
    await _play_media(ctrl, ["K", "L", "M"], QueueOption.REPLACE)

    await ctrl.restore("q1", snapshot)

    assert _order(ctrl) == shuffled
    assert ctrl._queue_data["q1"].queue.shuffle_enabled is True

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [*ORIGINAL, "X", "Y"]
