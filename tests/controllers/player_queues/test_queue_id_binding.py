"""Tests for the binding between the id of a queue and the id of its player."""

from __future__ import annotations

import pytest

from music_assistant.controllers.player_queues import PlayerQueuesController


@pytest.mark.parametrize("given_id", ["kitchen", "syncgroup_living", "unknown_id"])
def test_binding_returns_the_id_it_is_given(given_id: str) -> None:
    """A queue has its player's id, and an id that is no player or queue passes unchanged."""
    controller = PlayerQueuesController.__new__(PlayerQueuesController)

    assert controller.queue_id_for(given_id) == given_id
    assert controller.player_id_for(given_id) == given_id
    assert controller.player_id_for(controller.queue_id_for(given_id)) == given_id
