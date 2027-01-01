"""
Tests for ordering a shuffled queue for Smart Fades one batch at a time.

A shuffle orders only the first batch of upcoming items for their transitions. Playback orders the
next batch behind it once it gets close, so loading a queue never waits for all of it to be ordered
and smart shuffle keeps deciding which tracks come next.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, QueueOption
from music_assistant_models.media_items import ItemMapping, ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import CONF_VALUE_ENABLED
from music_assistant.controllers.music.recency import RecencySnapshot
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.constants import SMART_FADE_ORDERING_BATCH
from music_assistant.controllers.player_queues.smart_shuffle import SmartShuffle
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.models.audio_analysis import AudioAnalysisData
from tests.common import bare_queue_controller

QUEUE_ID = "q1"
NOW = 1_000_000_000
SMART_SHUFFLE = "music_assistant.controllers.player_queues.smart_shuffle"


def _item(index: int) -> QueueItem:
    """Build a queue item wrapping a track by an artist of its own."""
    name = f"t{index}"
    track = Track(
        item_id=name,
        provider="library",
        name=name,
        duration=180,
        artists=UniqueList(
            [
                ItemMapping(
                    item_id=f"a{index}",
                    provider="library",
                    name=f"Artist {index}",
                    media_type=MediaType.ARTIST,
                )
            ]
        ),
        provider_mappings={
            ProviderMapping(item_id=name, provider_domain="library", provider_instance="library")
        },
    )
    return QueueItem(
        queue_id=QUEUE_ID, queue_item_id=name, name=name, duration=180, media_item=track
    )


def _ids(items: list[QueueItem]) -> list[str]:
    return [item.queue_item_id for item in items]


def _controller(
    count: int = 80, current_index: int = 0, snapshot: RecencySnapshot | None = None
) -> tuple[PlayerQueuesController, PlayerQueueData]:
    """Build a bare controller playing a shuffled queue with Smart Fades ordering enabled."""
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    ctrl.mass = MagicMock()
    ctrl.mass.config.get_effective_player_queue_config_value = Mock(return_value=CONF_VALUE_ENABLED)
    # the default recency windows: a week for a single song, three hours for a duplicated one
    ctrl.mass.config.get_raw_core_config_value = Mock(
        side_effect=lambda _section, _key, default: default
    )
    ctrl.mass.music.recency.snapshot = AsyncMock(return_value=snapshot or RecencySnapshot(now=NOW))
    ctrl.mass.streams.is_smart_fades_active.return_value = True
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.update_next_item_on_player = Mock()  # type: ignore[method-assign]
    items = [_item(index) for index in range(count)]
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="Q1",
        available=True,
        items=count,
        state=PlaybackState.PLAYING,
        current_index=current_index,
        index_in_buffer=current_index,
        shuffle_enabled=True,
    )
    queue.smart_fades_active = True
    queue.current_item = items[current_index]
    queue_data = PlayerQueueData(queue=queue, items=items)
    ctrl._queue_data = {QUEUE_ID: queue_data}
    ctrl._smart_shuffle = SmartShuffle(ctrl)
    return ctrl, queue_data


@pytest.fixture
def ordered_batches(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], str | None]]:
    """Make each transition ordering reverse its batch, recording the batch and its anchor."""
    calls: list[tuple[list[str], str | None]] = []

    async def reverse(
        _mass: object,
        items: list[QueueItem],
        *,
        get_track: Callable[[QueueItem], Track | None],
        preceding_item: QueueItem | None = None,
        **_kwargs: object,
    ) -> list[QueueItem]:
        preceding_track = get_track(preceding_item) if preceding_item is not None else None
        calls.append((_ids(items), preceding_track.item_id if preceding_track else None))
        return list(reversed(items))

    monkeypatch.setattr(f"{SMART_SHUFFLE}._interleave", list)
    monkeypatch.setattr(f"{SMART_SHUFFLE}.order_queue_items", reverse)
    return calls


async def test_a_shuffle_orders_only_the_first_batch_and_remembers_its_end(
    ordered_batches: list[tuple[list[str], str | None]],
) -> None:
    """A shuffle orders the first batch behind the fixed item, and the queue remembers its end."""
    ctrl, queue_data = _controller()
    tail = queue_data.items[1:]

    arranged = await ctrl._smart_shuffle.arrange(
        queue_data.queue, tail, preceding_item=queue_data.items[0]
    )

    assert ordered_batches == [(_ids(tail[:SMART_FADE_ORDERING_BATCH]), "t0")]
    assert queue_data.fade_ordered_until == arranged[SMART_FADE_ORDERING_BATCH - 1].queue_item_id


async def test_a_shuffle_without_smart_fades_ordering_forgets_the_batch_end() -> None:
    """A reshuffle that orders nothing for Smart Fades leaves no stale batch end behind."""
    ctrl, queue_data = _controller()
    queue_data.queue.smart_fades_active = False
    queue_data.fade_ordered_until = "t40"

    await ctrl._smart_shuffle.arrange(
        queue_data.queue, queue_data.items[1:], preceding_item=queue_data.items[0]
    )

    assert queue_data.fade_ordered_until is None


@pytest.mark.parametrize(
    ("current_index", "buffered_index", "until_index"), [(20, 20, 24), (10, 11, 12)]
)
async def test_the_next_batch_is_ordered_behind_the_last_ordered_item(
    ordered_batches: list[tuple[list[str], str | None]],
    current_index: int,
    buffered_index: int,
    until_index: int,
) -> None:
    """The next batch starts right after the remembered item, which anchors its first transition."""
    ctrl, queue_data = _controller(current_index=current_index)
    queue_data.queue.index_in_buffer = buffered_index
    items = list(queue_data.items)
    queue_data.fade_ordered_until = f"t{until_index}"
    start, end = until_index + 1, until_index + 1 + SMART_FADE_ORDERING_BATCH

    await ctrl._smart_shuffle.order_next_batch(QUEUE_ID)

    assert ordered_batches == [(_ids(items[start:end]), f"t{until_index}")]
    assert _ids(queue_data.items) == _ids(
        [*items[:start], *reversed(items[start:end]), *items[end:]]
    )
    assert queue_data.fade_ordered_until == f"t{start}"


async def test_the_next_batch_is_ordered_behind_the_saved_batch_end_after_a_restart(
    ordered_batches: list[tuple[list[str], str | None]],
) -> None:
    """A queue saved with a batch end ahead of the player orders its next batch after a restart."""
    ctrl, queue_data = _controller(current_index=20)
    queue_data.fade_ordered_until = "t24"
    items = list(queue_data.items)

    restored = PlayerQueueData.from_cache(queue_data.to_cache(), queue_data.items_to_cache())
    # the player plays the restored queue from where it was, with Smart Fades on
    restored.queue.index_in_buffer = 20
    restored.queue.smart_fades_active = True
    ctrl._queue_data = {QUEUE_ID: restored}
    await ctrl._smart_shuffle.order_next_batch(QUEUE_ID)

    assert ordered_batches == [(_ids(items[25 : 25 + SMART_FADE_ORDERING_BATCH]), "t24")]
    assert restored.fade_ordered_until == "t25"


@pytest.mark.parametrize("ordered_until", [None, "t5", "t11"])
async def test_playback_waits_for_the_next_shuffle_without_a_batch_end_ahead(
    ordered_batches: list[tuple[list[str], str | None]], ordered_until: str | None
) -> None:
    """A lost batch end, or one the player has reached, leaves the items behind the player alone."""
    ctrl, queue_data = _controller(current_index=10)
    queue_data.queue.index_in_buffer = 11
    queue_data.fade_ordered_until = ordered_until
    items = queue_data.items

    await ctrl._smart_shuffle.order_next_batch(QUEUE_ID)

    assert not ordered_batches
    assert queue_data.items is items


def _edit_queue(ctrl: PlayerQueuesController, queue_data: PlayerQueueData) -> None:
    ctrl.update_items(QUEUE_ID, [*queue_data.items, _item(99)])


def _move_on(_ctrl: PlayerQueuesController, queue_data: PlayerQueueData) -> None:
    queue_data.queue.current_index = queue_data.queue.index_in_buffer = 21


def _remove_queue(ctrl: PlayerQueuesController, _queue_data: PlayerQueueData) -> None:
    ctrl._queue_data.pop(QUEUE_ID)


def _turn_ordering_off(_ctrl: PlayerQueuesController, queue_data: PlayerQueueData) -> None:
    queue_data.queue.smart_fades_active = False


@pytest.mark.parametrize("meanwhile", [_edit_queue, _move_on, _remove_queue, _turn_ordering_off])
async def test_the_next_batch_is_dropped_when_the_queue_changed_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
    meanwhile: Callable[[PlayerQueuesController, PlayerQueueData], None],
) -> None:
    """An edit, a track change, a removal or turning the ordering off wins over the batch."""
    ctrl, queue_data = _controller(current_index=20)
    queue_data.fade_ordered_until = "t24"
    original = _ids(queue_data.items)

    async def change_meanwhile(
        _mass: object, items: list[QueueItem], **_kwargs: object
    ) -> list[QueueItem]:
        meanwhile(ctrl, queue_data)
        return list(reversed(items))

    monkeypatch.setattr(f"{SMART_SHUFFLE}.order_queue_items", change_meanwhile)

    await ctrl._smart_shuffle.order_next_batch(QUEUE_ID)

    assert _ids(queue_data.items)[: len(original)] == original
    assert queue_data.fade_ordered_until == "t24"


async def test_the_next_batch_stops_at_the_items_autoplay_added(
    ordered_batches: list[tuple[list[str], str | None]],
) -> None:
    """The user's items and Autoplay's are ordered apart, so Autoplay's stay behind them."""
    ctrl, queue_data = _controller(current_index=20)
    items = list(queue_data.items)
    for item in items[30:]:
        item.added_by_autoplay = True
    queue_data.fade_ordered_until = "t24"

    await ctrl._smart_shuffle.order_next_batch(QUEUE_ID)
    await ctrl._smart_shuffle.order_next_batch(QUEUE_ID)

    end = 30 + SMART_FADE_ORDERING_BATCH
    assert ordered_batches == [(_ids(items[25:30]), "t24"), (_ids(items[30:end]), "t25")]
    assert _ids(queue_data.items) == _ids(
        [*items[:25], *reversed(items[25:30]), *reversed(items[30:end]), *items[end:]]
    )


async def test_the_next_batch_keeps_items_that_are_not_tracks_in_place() -> None:
    """A DJ clip stays right in front of the track it announces when its batch is ordered."""
    ctrl, queue_data = _controller(current_index=20)
    items = queue_data.items
    clip = QueueItem(queue_id=QUEUE_ID, queue_item_id="clip", name="DJ clip", duration=10)
    queue_data.items = [*items[:30], clip, *items[30:]]
    queue_data.fade_ordered_until = "t24"
    # alternating tempos give the transition ordering plenty to rearrange
    rows = {
        item.queue_item_id: AudioAnalysisData(
            duration=180.0,
            bpm=140.0 if index % 2 == 0 else 90.0,
            key="C",
            mode="major",
            rms_energy=[0.5] * 180,
        )
        for index, item in enumerate(items)
    }
    cast("MagicMock", ctrl.mass.streams.audio_analysis).get_audio_analysis = AsyncMock(
        side_effect=lambda item_id, *_args, **_kwargs: rows.get(item_id)
    )
    before = _ids(queue_data.items)

    await ctrl._smart_shuffle.order_next_batch(QUEUE_ID)

    after = _ids(queue_data.items)
    assert after[25:30] != before[25:30]
    assert after.index("clip") == 30
    assert after[31] == "t30"


@pytest.mark.usefixtures("ordered_batches")
async def test_a_shuffled_enqueue_remembers_the_end_of_its_first_batch() -> None:
    """The remembered batch end is the 25th item behind what stays fixed."""
    ctrl, queue_data = _controller(current_index=2)

    await ctrl._enqueue_with_option(
        QUEUE_ID, [_item(index) for index in range(100, 110)], QueueOption.ADD
    )

    # an add keeps the item after the playing one
    first_shuffled = 4
    marker = queue_data.items[first_shuffled + SMART_FADE_ORDERING_BATCH - 1]
    assert queue_data.fade_ordered_until == marker.queue_item_id


async def test_a_play_next_leaves_the_remembered_batch_end_alone() -> None:
    """A play next goes in as a block in its own order, so the ordered batch behind it stays."""
    ctrl, queue_data = _controller(current_index=2)
    queue_data.fade_ordered_until = "t20"
    before = _ids(queue_data.items)

    await ctrl._enqueue_with_option(
        QUEUE_ID, [_item(index) for index in range(100, 103)], QueueOption.NEXT
    )

    assert queue_data.fade_ordered_until == "t20"
    assert _ids(queue_data.items) == [*before[:3], "t100", "t101", "t102", *before[3:]]


@pytest.mark.parametrize(
    ("ordered_until", "scheduled"), [("t30", False), ("t25", True), ("t20", False), (None, False)]
)
def test_the_next_batch_is_scheduled_once_playback_gets_close(
    ordered_until: str | None, scheduled: bool
) -> None:
    """Playback asks for the next batch when only a few ordered items are left ahead of it."""
    ctrl, queue_data = _controller(current_index=20)
    queue_data.fade_ordered_until = ordered_until

    ctrl._smart_shuffle.schedule_next_batch(queue_data.queue)

    call_later = cast("Mock", ctrl.mass.call_later)
    assert call_later.called is scheduled
    if scheduled:
        assert call_later.call_args.args[1] == ctrl._smart_shuffle.order_next_batch
        assert call_later.call_args.kwargs["task_id"] == f"order_next_fade_batch_{QUEUE_ID}"


@pytest.mark.parametrize(
    ("attribute", "value"),
    [("is_dynamic", True), ("shuffle_enabled", False), ("smart_fades_active", False)],
)
def test_the_next_batch_is_only_scheduled_for_a_smart_fades_shuffled_queue(
    attribute: str, value: bool
) -> None:
    """A dynamic queue orders its own refill batches; without the ordering there is no batch."""
    ctrl, queue_data = _controller(current_index=20)
    queue_data.fade_ordered_until = "t22"
    setattr(queue_data.queue, attribute, value)

    ctrl._smart_shuffle.schedule_next_batch(queue_data.queue)

    cast("Mock", ctrl.mass.call_later).assert_not_called()


def test_the_next_batch_is_not_scheduled_without_planned_fades() -> None:
    """Smart crossfade that plans no transitions has nothing to order a batch for."""
    ctrl, queue_data = _controller(current_index=20)
    queue_data.fade_ordered_until = "t22"
    cast("MagicMock", ctrl.mass.streams).plans_smart_fades = lambda queue_id: queue_id != QUEUE_ID

    ctrl._smart_shuffle.schedule_next_batch(queue_data.queue)

    cast("Mock", ctrl.mass.call_later).assert_not_called()


def test_a_track_change_asks_for_the_next_batch() -> None:
    """Every change of the playing item checks whether the next batch is due, nothing else does."""
    ctrl, queue_data = _controller(count=10)
    smart_shuffle = Mock()
    ctrl._smart_shuffle = smart_shuffle

    def player_plays(queue_item_id: str) -> None:
        player: Any = SimpleNamespace(
            player_id=QUEUE_ID,
            resolve_output_protocol=lambda: SimpleNamespace(
                current_media=SimpleNamespace(
                    source_id=QUEUE_ID, queue_item_id=queue_item_id, uri=None
                )
            ),
            name="Q1",
            available=True,
            playback_state=PlaybackState.PLAYING,
            fake_paused=False,
            corrected_elapsed_time=10,
            group_members=[],
        )
        ctrl._update_queue_from_player(player)

    player_plays("t0")
    player_plays("t0")
    player_plays("t1")

    assert smart_shuffle.schedule_next_batch.call_count == 2
    smart_shuffle.schedule_next_batch.assert_called_with(queue_data.queue)
