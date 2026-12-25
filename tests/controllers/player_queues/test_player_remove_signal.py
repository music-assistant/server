"""Tests for the final queue state published when a player leaves the registry."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import EventType, PlaybackState
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller, bind_queue_id

PLAYER_ID = "p1"


@pytest.mark.parametrize("permanent", [False, True])
def test_removed_queue_is_published_idle(permanent: bool) -> None:
    """Clients get a last QUEUE_UPDATED so a removed playing queue does not stay playing."""
    ctrl = bare_queue_controller()
    ctrl.mass = MagicMock()
    queue_id = bind_queue_id(ctrl, PLAYER_ID)
    queue = PlayerQueue(
        queue_id=queue_id,
        active=True,
        display_name="Kitchen",
        available=True,
        items=0,
        state=PlaybackState.PLAYING,
    )
    ctrl._queue_data = {queue_id: PlayerQueueData(queue=queue)}
    ctrl._managed_pool = MagicMock()

    ctrl.on_player_remove(PLAYER_ID, permanent=permanent)

    ctrl.mass.signal_event.assert_called_once_with(
        EventType.QUEUE_UPDATED, object_id=queue_id, data=queue
    )
    assert queue.state == PlaybackState.IDLE
    assert queue_id not in ctrl._queue_data
