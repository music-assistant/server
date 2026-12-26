"""Tests for hiding what a queue item is on the displays that show it."""

from __future__ import annotations

from unittest.mock import MagicMock

from music_assistant_models.enums import ImageType, MediaType
from music_assistant_models.media_items import (
    ItemMapping,
    MediaItemImage,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import MASS_LOGO_ONLINE
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

QUEUE_ID = "q1"
COVER_URL = "http://ma/cover.jpg"


def _queue_item() -> QueueItem:
    """Return a queue item that holds a track with an artist, an album and a cover."""
    track = Track(
        item_id="t1",
        provider="test",
        name="Song",
        version="Live",
        duration=300,
        artists=UniqueList(
            [ItemMapping(media_type=MediaType.ARTIST, item_id="a1", provider="test", name="Band")]
        ),
        album=ItemMapping(media_type=MediaType.ALBUM, item_id="b1", provider="test", name="Record"),
        provider_mappings={
            ProviderMapping(item_id="t1", provider_domain="test", provider_instance="test")
        },
    )
    queue_item = QueueItem.from_media_item(QUEUE_ID, track)
    queue_item.image = MediaItemImage(type=ImageType.THUMB, path="cover.jpg", provider="test")
    return queue_item


def _controller(queue_item: QueueItem) -> tuple[PlayerQueuesController, MagicMock]:
    """
    Return a bare controller with a queue that holds one item, and its signal_update mock.

    :param queue_item: The item on the queue.
    """
    ctrl = bare_queue_controller()
    queue_data = PlayerQueueData(queue=MagicMock())
    queue_data.session_id = "session1"
    queue_data.items = [queue_item]
    ctrl._queue_data = {QUEUE_ID: queue_data}
    ctrl.mass = MagicMock()
    ctrl.mass.metadata.get_image_url.return_value = COVER_URL
    signal_update = MagicMock()
    ctrl.signal_update = signal_update  # type: ignore[method-assign]
    return ctrl, signal_update


async def test_a_hidden_item_goes_to_the_player_under_its_other_title() -> None:
    """The player gets the title and the logo, and the real item once it is shown again."""
    queue_item = _queue_item()
    ctrl, _ = _controller(queue_item)
    shown = await ctrl.player_media_from_queue_item(queue_item)

    ctrl.set_shown_as(QUEUE_ID, queue_item.queue_item_id, "Music Quiz")
    hidden = await ctrl.player_media_from_queue_item(queue_item)

    assert (hidden.title, hidden.image_url) == ("Music Quiz", MASS_LOGO_ONLINE)
    assert not hidden.artist
    assert not hidden.album
    assert (hidden.uri, hidden.duration) == (shown.uri, shown.duration)
    assert hidden.queue_item_id == shown.queue_item_id

    ctrl.set_shown_as(QUEUE_ID, queue_item.queue_item_id, None)

    assert await ctrl.player_media_from_queue_item(queue_item) == shown
    assert (shown.title, shown.artist, shown.album) == ("Song (Live)", "Band", "Record")
    assert shown.image_url == COVER_URL


def test_only_a_change_is_signaled() -> None:
    """Hiding a hidden item, showing a shown one and naming an unknown one do nothing."""
    queue_item = _queue_item()
    ctrl, signal_update = _controller(queue_item)

    ctrl.set_shown_as(QUEUE_ID, queue_item.queue_item_id, None)
    ctrl.set_shown_as(QUEUE_ID, "unknown", "Music Quiz")
    ctrl.set_shown_as("unknown", queue_item.queue_item_id, "Music Quiz")
    signal_update.assert_not_called()

    for title in ("Music Quiz", "Music Quiz", None, None):
        ctrl.set_shown_as(QUEUE_ID, queue_item.queue_item_id, title)

    assert [call.args for call in signal_update.call_args_list] == [(QUEUE_ID,)] * 2
    assert queue_item.extra_attributes == {}
