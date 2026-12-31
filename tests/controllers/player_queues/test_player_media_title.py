"""Tests that PlayerMedia sent to a player shows the version of the item in its title."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import ItemMapping, ProviderMapping, Track, UniqueList
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

QUEUE_ID = "q1"


def _controller() -> PlayerQueuesController:
    """Build a bare controller with a single queue."""
    ctrl = bare_queue_controller()
    queue_data = PlayerQueueData(queue=MagicMock())
    queue_data.session_id = "session1"
    ctrl._queue_data = {QUEUE_ID: queue_data}
    ctrl.mass = MagicMock()
    return ctrl


@pytest.mark.parametrize(
    ("version", "expected_title"),
    [("Live", "Song (Live)"), ("", "Song")],
)
async def test_title_shows_version(version: str, expected_title: str) -> None:
    """The title is the name of the track, followed by its version when it has one."""
    track = Track(
        item_id="t1",
        provider="test",
        name="Song",
        version=version,
        duration=300,
        artists=UniqueList(
            [ItemMapping(media_type=MediaType.ARTIST, item_id="a1", provider="test", name="Band")]
        ),
        provider_mappings={
            ProviderMapping(item_id="t1", provider_domain="test", provider_instance="test")
        },
    )
    queue_item = QueueItem.from_media_item(QUEUE_ID, track)

    media = await _controller().player_media_from_queue_item(queue_item)

    assert media.title == expected_title
    assert media.artist == "Band"
