"""Every field of a queue says what a move of the music to another player does with it."""

from __future__ import annotations

import copy
import dataclasses
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

from music_assistant_models.enums import MediaType, PlaybackState, SleepTimerMode
from music_assistant_models.media_items import ItemMapping
from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry

from music_assistant.controllers.player_queues.state import (
    FIELDS_OF_THE_PLAYER,
    FIELDS_RESET_BY_A_MOVE,
    FIELDS_THAT_MOVE,
    PLAY_STATE_OF_THE_PLAYER,
    PlayerQueueData,
    SleepTimerTarget,
)

from .test_queue_snapshot import QUEUE_ID
from .test_transfer_queue import _content_transfer

if TYPE_CHECKING:
    from music_assistant.controllers.player_queues import PlayerQueuesController

# recomputed on both queues of a move, for the player each of them belongs to then
DERIVED_FLAGS = frozenset(
    {
        "queue.crossfade_available",
        "queue.smart_fades_active",
        "queue.smart_shuffle_active",
        "queue.last_locked_index",
    }
)


def test_every_field_of_a_queue_is_in_exactly_one_swap_group() -> None:
    """A field in none of the groups, in more than one, or a group naming a gone field fails."""
    queue_fields = {f"queue.{field.name}" for field in dataclasses.fields(PlayerQueue)} | {
        field.name for field in dataclasses.fields(PlayerQueueData) if field.name != "queue"
    }
    placed = [*FIELDS_THAT_MOVE, *FIELDS_OF_THE_PLAYER, *FIELDS_RESET_BY_A_MOVE]

    unplaced = sorted(queue_fields - set(placed))
    assert not unplaced, (
        f"place these fields in one of the swap groups in `player_queues/state.py`: {unplaced}"
    )
    in_more_than_one = sorted({name for name in placed if placed.count(name) > 1})
    assert not in_more_than_one, f"these fields are in more than one swap group: {in_more_than_one}"
    gone = sorted(set(placed) - queue_fields)
    assert not gone, f"these fields of a swap group no longer exist: {gone}"


async def test_a_queue_that_plays_on_keeps_its_play_and_the_target_queue_starts_over() -> None:
    """
    A move of a playing queue keeps its play on the queue, and empties the target as a move does.

    The moved queue keeps every field that moves, everything that describes its play and its
    play state. The two queues exchange only the player's name, availability and overlay. The
    target queue's play goes back to its defaults, and it gets the content a stopped move gives
    it. It is idle, and not active while the player it goes to still names the moved queue.
    """
    with patch("time.time", return_value=1_000.0):
        stopped_ctrl = _marked_transfer()
        stopped_ctrl._swap_queues(QUEUE_ID, "tgt", 0)
        ctrl = _marked_transfer()
        moved = ctrl._queue_data[QUEUE_ID]
        emptied = ctrl._queue_data["tgt"]
        moved_before = _values(moved)
        emptied_before = _values(emptied)

        ctrl._swap_queues(QUEUE_ID, "tgt", None)

    assert (ctrl.queue_id_for("tgt"), ctrl.queue_id_for("src")) == (QUEUE_ID, "tgt")
    stopped_emptied = stopped_ctrl._queue_data["tgt"]
    for name in sorted(FIELDS_THAT_MOVE):
        assert _value(moved, name) == moved_before[name], f"{name} of the moved queue"
        assert _value(emptied, name) == _value(stopped_emptied, name), f"{name} of the target"
    for name in sorted(FIELDS_OF_THE_PLAYER - PLAY_STATE_OF_THE_PLAYER):
        assert _value(moved, name) == emptied_before[name], f"{name} of the moved queue"
        assert _value(emptied, name) == moved_before[name], f"{name} of the target"
    for name in sorted(PLAY_STATE_OF_THE_PLAYER):
        assert _value(moved, name) == moved_before[name], f"{name} of the moved queue"
    assert (emptied.queue.state, emptied.queue.active) == (PlaybackState.IDLE, False)
    for name in sorted(FIELDS_RESET_BY_A_MOVE - DERIVED_FLAGS):
        assert _value(moved, name) == moved_before[name], f"{name} of the moved queue"
        assert _value(emptied, name) == _default(name), f"{name} of the target"


async def test_the_target_queue_of_a_queue_that_plays_on_is_active_for_a_player_that_names_it() -> (
    None
):
    """The target queue is idle, and active once its new player names it, or no queue, as source."""
    ctrl = _marked_transfer(source_player_source=None)

    ctrl._swap_queues(QUEUE_ID, "tgt", None)

    emptied = ctrl._queue_data["tgt"].queue
    assert (emptied.state, emptied.active) == (PlaybackState.IDLE, True)


def _marked_transfer(source_player_source: str | None = QUEUE_ID) -> PlayerQueuesController:
    """
    Build the content transfer, with a value of its own in every field of the play and the player.

    The source queue plays; the target queue is paused. Each field of `FIELDS_OF_THE_PLAYER` and
    `FIELDS_RESET_BY_A_MOVE` holds another value on each queue, none of them its default.

    :param source_player_source: The source the player of the source queue names.
    """
    ctrl, _ = _content_transfer()
    players = {
        "src": MagicMock(player_id="src", active_source=source_player_source, fake_paused=False),
        "tgt": MagicMock(player_id="tgt", fake_paused=False),
    }
    mass = cast("MagicMock", ctrl.mass)
    mass.players.get_player.side_effect = players.get
    mass.players.iter_players.return_value = []
    mass.config.get_raw_core_config_value.return_value = True
    moved = ctrl._queue_data[QUEUE_ID]
    moved.items_cache_dirty = True
    for name, value in _distinct_values("src", playing=True).items():
        _set(moved, name, value)
    for name, value in _distinct_values("tgt", playing=False).items():
        _set(ctrl._queue_data["tgt"], name, value)
    return ctrl


def _distinct_values(marker: str, *, playing: bool) -> dict[str, Any]:
    """
    Return a value other than the default for each field of the player and of the play.

    :param marker: Makes the values of one queue differ from those of another.
    :param playing: Whether the queue plays; else it is paused.
    """
    entry = PlayLogEntry(f"{marker}-item", seconds_streamed=12.0)
    target = SleepTimerTarget(SleepTimerMode.END_OF_ITEM, f"{marker}-item", 30.0)
    return {
        "queue.active": playing,
        "queue.display_name": marker,
        "queue.available": playing,
        "queue.state": PlaybackState.PLAYING if playing else PlaybackState.PAUSED,
        "queue.overlay_enabled": playing,
        "queue.overlay_source": ItemMapping(
            media_type=MediaType.RADIO, item_id=marker, provider="test", name=marker
        ),
        "queue.overlay_volume": 40 if playing else 70,
        "queue.index_in_buffer": 1 if playing else 2,
        "queue.flow_mode": True,
        "halted_by_command": True,
        "prev_state": {"current_item_id": f"{marker}-item", "last_playing_elapsed_time": 12},
        "flow_mode_stream_log": [entry],
        "flow_log_entry_playing": entry,
        "transitioning": True,
        "session_id": f"{marker}-session",
        "started_session_id": f"{marker}-started",
        "played_session_id": f"{marker}-played",
        "last_served_item_id": f"{marker}-item",
        "served_item_ids": {f"{marker}-item": f"{marker}-session"},
        "pending_skip_seconds": 7 if playing else 9,
        "pending_skip_item_id": f"{marker}-item",
        "sleep_timer_target": target,
        "sleep_timer_stopped_target": target,
    }


def _values(queue_data: PlayerQueueData) -> dict[str, Any]:
    """Return a copy of every field of a queue, by the name a swap group gives it."""
    names = FIELDS_THAT_MOVE | FIELDS_OF_THE_PLAYER | FIELDS_RESET_BY_A_MOVE
    return {name: copy.copy(_value(queue_data, name)) for name in names}


def _value(queue_data: PlayerQueueData, name: str) -> Any:
    """Return a field of a queue by the name a swap group gives it."""
    if name.startswith("queue."):
        return getattr(queue_data.queue, name.removeprefix("queue."))
    return getattr(queue_data, name)


def _set(queue_data: PlayerQueueData, name: str, value: Any) -> None:
    """Set a field of a queue by the name a swap group gives it."""
    if name.startswith("queue."):
        setattr(queue_data.queue, name.removeprefix("queue."), value)
    else:
        setattr(queue_data, name, value)


def _default(name: str) -> Any:
    """Return the default of a field of a queue, by the name a swap group gives it."""
    owner = PlayerQueue if name.startswith("queue.") else PlayerQueueData
    field = next(
        item for item in dataclasses.fields(owner) if item.name == name.rsplit(".", maxsplit=1)[-1]
    )
    if field.default_factory is not dataclasses.MISSING:
        return field.default_factory()
    return field.default
