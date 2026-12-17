"""Tests for the queue that a source of a player stands for."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from music_assistant.controllers.players import PlayerController
from tests.common import bare_player_controller, use_queue_id_binding


def _players(*, own_queue_prefix: str | None = None) -> PlayerController:
    """
    Return a players controller over a queue controller that binds queue and player ids.

    :param own_queue_prefix: Give the queue of a player this prefix before the player's id,
        instead of the player's own id as the server does.
    """
    players = bare_player_controller()
    mass = MagicMock()
    use_queue_id_binding(mass.player_queues)
    if own_queue_prefix is not None:
        mass.player_queues.queue_id_for = MagicMock(
            side_effect=lambda player_id: f"{own_queue_prefix}{player_id}"
        )
    players.mass = mass
    return players


@pytest.mark.parametrize("source", [None, "", "kitchen"])
def test_no_source_or_the_own_id_stands_for_the_own_queue(source: str | None) -> None:
    """No source, an empty one or the player's own id gives the id of the player's own queue."""
    players = _players(own_queue_prefix="queue_of_")

    assert players.queue_id_for_source("kitchen", source) == "queue_of_kitchen"


@pytest.mark.parametrize("source", ["queue_of_living", "living", "spotify_connect--abc"])
def test_any_other_source_is_returned_as_it_is(source: str) -> None:
    """A queue id, the id of another player or a source that is no queue is not mapped."""
    players = _players(own_queue_prefix="queue_of_")

    assert players.queue_id_for_source("kitchen", source) == source


@pytest.mark.parametrize(("source", "expected"), [(None, "kitchen"), ("living", "living")])
def test_the_own_queue_has_the_players_id(source: str | None, expected: str) -> None:
    """With the server's binding the own queue of a player has the player's id."""
    assert _players().queue_id_for_source("kitchen", source) == expected
