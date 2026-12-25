"""
Tests for handing the next track to a Cast receiver.

The next track is handed over again whenever the receiver asks for the current one a
second time, as it does for the rest of a file it fetched in parts. An insert adds to the
receiver's own queue, so a track it already holds as its next one must not go in twice:
the copy would play when the queue has ended.
"""

from __future__ import annotations

from functools import partial
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.player import PlayerMedia

from music_assistant.providers.chromecast.player import ChromecastPlayer

_BASE_URL = "http://192.168.1.124:8097/single/s1/q1"
_NEXT_URL = f"{_BASE_URL}/item2/p1.mp3"
_MEDIA = PlayerMedia(uri="library://track/2", title="Next", duration=198, queue_item_id="item2")


async def test_a_track_the_receiver_holds_as_its_next_is_not_queued_again() -> None:
    """Handing over the track the receiver already holds as its next one sends nothing."""
    fake = _fake_cast([_queue_item(1, "item1"), _queue_item(2, "item2")])

    await _enqueue(fake)

    fake.cc.media_controller.send_message.assert_not_called()


async def test_a_new_next_track_goes_in_before_the_one_the_receiver_holds() -> None:
    """A track that now follows the current one is put ahead of the receiver's own next."""
    fake = _fake_cast([_queue_item(1, "item1"), _queue_item(2, "item3")])

    await _enqueue(fake)

    message = _sent(fake)
    assert message["type"] == "QUEUE_INSERT"
    assert message["insertBefore"] == 2
    assert [item["media"]["contentId"] for item in message["items"]] == [_NEXT_URL]


async def test_the_next_track_is_added_at_the_end_when_the_receiver_holds_none() -> None:
    """With nothing after the current track, the next one is added at the end."""
    fake = _fake_cast([_queue_item(1, "item1")])

    await _enqueue(fake)

    message = _sent(fake)
    assert message["type"] == "QUEUE_INSERT"
    assert message["insertBefore"] is None


async def _enqueue(fake: MagicMock) -> None:
    await ChromecastPlayer.enqueue_next_media(cast("ChromecastPlayer", fake), _MEDIA)


def _sent(fake: MagicMock) -> dict[str, Any]:
    """Return the one message the receiver was sent."""
    fake.cc.media_controller.send_message.assert_called_once()
    message: dict[str, Any] = fake.cc.media_controller.send_message.call_args.kwargs["data"]
    return message


def _queue_item(item_id: int, queue_item_id: str) -> dict[str, Any]:
    """
    Build an item as a receiver lists it in the queue of its media status.

    :param item_id: The id the receiver gave the item.
    :param queue_item_id: The queue item its stream URL is of.
    """
    return {
        "itemId": item_id,
        "media": {
            "contentId": f"{_BASE_URL}/{queue_item_id}/p1.mp3",
            # the uri of the media item, never the stream URL
            "customData": {"uri": "library://track/9", "queue_item_id": queue_item_id},
        },
    }


def _fake_cast(items: list[dict[str, Any]]) -> MagicMock:
    """
    Build a MagicMock Cast player whose receiver plays the first of the given items.

    :param items: The queue the receiver reports, the current item first.
    """
    fake = MagicMock()
    fake.protocol_id = "p1"
    fake.provider.mass.streams.resolve_stream_url = AsyncMock(return_value=_NEXT_URL)
    fake._create_cc_media_item = partial(
        ChromecastPlayer._create_cc_media_item, cast("ChromecastPlayer", fake)
    )
    status = fake.cc.media_controller.status
    status.current_item_id = items[0]["itemId"]
    status.items = items
    status.media_session_id = 1
    return fake
