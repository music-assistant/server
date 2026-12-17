"""Tests that starting an item releases the source slots its own queue no longer needs."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.models.music_provider import MusicProvider
from tests.common import bare_queue_controller

QUEUE_ID = "q1"
LIMITED = "limited--1"
UNLIMITED = "local--1"


def _item(
    queue_id: str,
    item_id: str,
    provider: str | None,
    buffering: bool = True,
    valid: bool = False,
) -> QueueItem:
    """
    Build a queue item, optionally with a buffer attached to its stream details.

    :param queue_id: The queue the item belongs to.
    :param item_id: The queue item id.
    :param provider: Provider instance owning the source, or None for an item without details.
    :param buffering: Whether the attached buffer is still filling from its source.
    :param valid: Whether the attached buffer can serve the position the item starts from.
    """
    queue_item = QueueItem(queue_id=queue_id, queue_item_id=item_id, name=item_id, duration=180)
    if provider is None:
        return queue_item
    audio_buffer = MagicMock(spec=AudioBuffer)
    audio_buffer.is_buffering = buffering
    audio_buffer.has_error = False
    audio_buffer.is_valid.return_value = valid
    audio_buffer.clear = AsyncMock()
    queue_item.streamdetails = StreamDetails(
        provider=provider,
        item_id=item_id,
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.TRACK,
        stream_type=StreamType.HTTP,
        path=f"http://test.invalid/{item_id}.mp3",
    )
    queue_item.streamdetails.buffer = audio_buffer
    return queue_item


def _controller(*queues: tuple[str, list[QueueItem]]) -> PlayerQueuesController:
    """Build a bare controller holding the given queues and their items."""
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    ctrl._queue_data = {
        queue_id: PlayerQueueData(queue=MagicMock(), items=items, session_id=queue_id)
        for queue_id, items in queues
    }
    limited = MagicMock(spec=MusicProvider)
    limited.name = "Limited"
    limited.max_concurrent_streams = 2
    # pinned rather than left to MagicMock truthiness: this decides whether a prewarm survives
    limited.has_available_stream_slot = True
    unlimited = MagicMock(spec=MusicProvider)
    unlimited.name = "Local"
    unlimited.max_concurrent_streams = None
    unlimited.has_available_stream_slot = True
    providers = {LIMITED: limited, UNLIMITED: unlimited}
    ctrl.mass = MagicMock()
    ctrl.mass.get_provider.side_effect = lambda instance, **_kwargs: providers.get(instance)
    return ctrl


def _limited_double(ctrl: PlayerQueuesController) -> MagicMock:
    """Return the slot-limited provider double the controller resolves LIMITED to."""
    return cast("MagicMock", ctrl.mass.get_provider(LIMITED))


async def test_starting_an_item_aborts_the_other_filling_sources_of_its_queue() -> None:
    """A still-filling source of a preceding item in the same queue hands its slot over."""
    target = _item(QUEUE_ID, "target", LIMITED)
    filling = _item(QUEUE_ID, "filling", LIMITED)
    ctrl = _controller((QUEUE_ID, [filling, target]))

    await ctrl._abort_superseded_source_buffers(target)

    # the aborted buffer stays attached so the flow stream can see the abort
    assert filling.streamdetails is not None
    assert filling.streamdetails.buffer is not None
    filling.streamdetails.buffer.clear.assert_awaited_once()
    assert target.streamdetails is not None
    assert target.streamdetails.buffer is not None
    assert target.streamdetails.buffer.clear.await_count == 0


async def test_the_started_items_successor_keeps_its_prewarm() -> None:
    """A resume or seek must not cost the crossfade prewarm of the upcoming track."""
    target = _item(QUEUE_ID, "target", LIMITED)
    upcoming = _item(QUEUE_ID, "upcoming", LIMITED)
    stale = _item(QUEUE_ID, "stale", LIMITED)
    ctrl = _controller((QUEUE_ID, [target, upcoming, stale]))

    await ctrl._abort_superseded_source_buffers(target)

    assert upcoming.streamdetails is not None
    assert upcoming.streamdetails.buffer is not None
    assert upcoming.streamdetails.buffer.clear.await_count == 0
    assert stale.streamdetails is not None
    assert stale.streamdetails.buffer is not None
    stale.streamdetails.buffer.clear.assert_awaited_once()


async def test_a_saturated_provider_takes_back_the_successors_prewarm() -> None:
    """A prewarm may not sit on the last slot the item being started needs."""
    target = _item(QUEUE_ID, "target", LIMITED)
    upcoming = _item(QUEUE_ID, "upcoming", LIMITED)
    ctrl = _controller((QUEUE_ID, [target, upcoming]))
    _limited_double(ctrl).has_available_stream_slot = False

    await ctrl._abort_superseded_source_buffers(target)

    assert upcoming.streamdetails is not None
    assert upcoming.streamdetails.buffer is not None
    upcoming.streamdetails.buffer.clear.assert_awaited_once()
    assert target.streamdetails is not None
    assert target.streamdetails.buffer is not None
    assert target.streamdetails.buffer.clear.await_count == 0


async def test_freeing_a_slot_first_lets_the_successor_keep_its_prewarm() -> None:
    """The prewarm is only given up when aborting the stale sources did not free a slot."""
    stale = _item(QUEUE_ID, "stale", LIMITED)
    target = _item(QUEUE_ID, "target", LIMITED)
    upcoming = _item(QUEUE_ID, "upcoming", LIMITED)
    ctrl = _controller((QUEUE_ID, [stale, target, upcoming]))
    provider = _limited_double(ctrl)
    provider.has_available_stream_slot = False

    async def _release_slot() -> None:
        provider.has_available_stream_slot = True

    assert stale.streamdetails is not None
    assert stale.streamdetails.buffer is not None
    stale.streamdetails.buffer.clear.side_effect = _release_slot

    await ctrl._abort_superseded_source_buffers(target)

    # the successor is only re-checked after the stale aborts, so it survives
    stale.streamdetails.buffer.clear.assert_awaited_once()
    assert upcoming.streamdetails is not None
    assert upcoming.streamdetails.buffer is not None
    assert upcoming.streamdetails.buffer.clear.await_count == 0


async def test_an_item_resuming_from_its_own_buffer_leaves_the_successors_prewarm_alone() -> None:
    """A buffer that still serves the start position opens no source, so no slot is needed."""
    target = _item(QUEUE_ID, "target", LIMITED, valid=True)
    upcoming = _item(QUEUE_ID, "upcoming", LIMITED)
    ctrl = _controller((QUEUE_ID, [target, upcoming]))
    _limited_double(ctrl).has_available_stream_slot = False

    await ctrl._abort_superseded_source_buffers(target, seek_position_ms=168_000)

    assert target.streamdetails is not None
    assert target.streamdetails.buffer is not None
    target.streamdetails.buffer.is_valid.assert_called_once_with(168_000)
    assert upcoming.streamdetails is not None
    assert upcoming.streamdetails.buffer is not None
    assert upcoming.streamdetails.buffer.clear.await_count == 0


@pytest.mark.parametrize(
    ("valid", "has_error"),
    [(False, False), (True, True)],
    ids=["cannot_serve_seek", "producer_failed"],
)
async def test_a_buffer_that_cannot_resume_the_started_item_frees_the_successors_slot(
    valid: bool, has_error: bool
) -> None:
    """The started item opens a new source, so a saturated provider takes the prewarm back."""
    target = _item(QUEUE_ID, "target", LIMITED, valid=valid)
    upcoming = _item(QUEUE_ID, "upcoming", LIMITED)
    ctrl = _controller((QUEUE_ID, [target, upcoming]))
    _limited_double(ctrl).has_available_stream_slot = False
    assert target.streamdetails is not None
    assert target.streamdetails.buffer is not None
    target.streamdetails.buffer.has_error = has_error

    await ctrl._abort_superseded_source_buffers(target, seek_position_ms=168_000)

    assert upcoming.streamdetails is not None
    assert upcoming.streamdetails.buffer is not None
    upcoming.streamdetails.buffer.clear.assert_awaited_once()


async def test_completed_and_unlimited_sources_are_left_alone() -> None:
    """Only a source that still holds a capped provider slot is worth aborting."""
    target = _item(QUEUE_ID, "target", LIMITED)
    completed = _item(QUEUE_ID, "completed", LIMITED, buffering=False)
    unlimited = _item(QUEUE_ID, "unlimited", UNLIMITED)
    ctrl = _controller((QUEUE_ID, [completed, unlimited, target]))

    await ctrl._abort_superseded_source_buffers(target)

    for item in (completed, unlimited):
        assert item.streamdetails is not None
        assert item.streamdetails.buffer is not None
        assert item.streamdetails.buffer.clear.await_count == 0


async def test_other_queues_keep_their_sources() -> None:
    """Playback on one queue never takes a source away from another queue."""
    target = _item(QUEUE_ID, "target", LIMITED)
    other = _item("q2", "other", LIMITED)
    ctrl = _controller((QUEUE_ID, [target]), ("q2", [other]))

    await ctrl._abort_superseded_source_buffers(target)

    assert other.streamdetails is not None
    assert other.streamdetails.buffer is not None
    assert other.streamdetails.buffer.clear.await_count == 0


async def test_a_failed_items_filling_source_is_released() -> None:
    """A track the player gave up on hands its slot to whatever the player moves on to."""
    failed = _item(QUEUE_ID, "failed", LIMITED)
    upcoming = _item(QUEUE_ID, "upcoming", LIMITED)
    ctrl = _controller((QUEUE_ID, [failed, upcoming]))

    await ctrl.release_failed_item_source(QUEUE_ID, "failed")

    assert failed.streamdetails is not None
    assert failed.streamdetails.buffer is not None
    failed.streamdetails.buffer.clear.assert_awaited_once()
    assert upcoming.streamdetails is not None
    assert upcoming.streamdetails.buffer is not None
    assert upcoming.streamdetails.buffer.clear.await_count == 0


async def test_releasing_a_failed_item_leaves_finished_and_unlimited_sources_alone() -> None:
    """Only a source that still holds a capped provider slot is worth cancelling."""
    completed = _item(QUEUE_ID, "completed", LIMITED, buffering=False)
    unlimited = _item(QUEUE_ID, "unlimited", UNLIMITED)
    ctrl = _controller((QUEUE_ID, [completed, unlimited]))

    await ctrl.release_failed_item_source(QUEUE_ID, "completed")
    await ctrl.release_failed_item_source(QUEUE_ID, "unlimited")
    # an item the queue no longer holds, and a queue that does not exist, are no-ops
    await ctrl.release_failed_item_source(QUEUE_ID, "unknown")
    await ctrl.release_failed_item_source("no_such_queue", "completed")

    for item in (completed, unlimited):
        assert item.streamdetails is not None
        assert item.streamdetails.buffer is not None
        assert item.streamdetails.buffer.clear.await_count == 0
