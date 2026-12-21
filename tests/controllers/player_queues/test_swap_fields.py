"""Every field of a queue says what a move of the music to another player does with it."""

from __future__ import annotations

import dataclasses

from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.player_queues.state import (
    FIELDS_OF_THE_PLAYER,
    FIELDS_RESET_BY_A_MOVE,
    FIELDS_THAT_MOVE,
    PlayerQueueData,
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
