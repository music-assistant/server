"""An audiobook or episode rewinds a little when it resumes, as its user prefers."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import PlaybackState
from music_assistant_models.media_items import (
    Audiobook,
    MediaItemChapter,
    ProviderMapping,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import rewind_seconds
from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.helpers.datetime import utc
from tests.common import bare_queue_controller

QUEUE_ID = "queue_1"
MAPPING = ProviderMapping(item_id="book_1", provider_domain="abs", provider_instance="abs_1")


@pytest.mark.parametrize(
    ("paused_for", "max_rewind", "fixed", "growing"),
    [
        (59, 30, 0, 0),
        (60, 30, 30, 5.4),
        (1800, 30, 30, 17.5),
        (3600, 30, 30, 30),
        (86400, 30, 30, 30),
        (86400, 0, 0, 0),
        # a maximum below the usual minimum still holds
        (60, 3, 3, 3),
        # a clock that was set back
        (-100, 30, 0, 0),
    ],
)
def test_rewind_seconds(paused_for: float, max_rewind: int, fixed: float, growing: float) -> None:
    """The rewind is the same after every pause, or grows to its maximum within an hour."""
    assert rewind_seconds(paused_for, max_rewind, grows_with_pause=False) == fixed
    assert rewind_seconds(paused_for, max_rewind, grows_with_pause=True) == pytest.approx(
        growing, abs=0.1
    )


def _book_item(paused_for: int | None = 3600, speed: float = 1.0) -> QueueItem:
    book = Audiobook(
        item_id="book_1", provider="abs_1", name="Book", duration=5000, provider_mappings={MAPPING}
    )
    book.resume_position_ms = 1000500
    if paused_for is not None:
        book.resume_position_timestamp = utc() - timedelta(seconds=paused_for)
    return QueueItem(
        queue_id=QUEUE_ID,
        queue_item_id="item_1",
        name="Book",
        duration=5000,
        media_item=book,
        userid="user_1",
        extra_attributes={"playback_speed": speed},
    )


def _controller(item: QueueItem, preferences: dict[str, Any]) -> PlayerQueuesController:
    controller = bare_queue_controller()
    controller.mass = MagicMock()
    user = User(user_id="user_1", username="u", role=UserRole.USER, preferences=preferences)
    controller.mass.webserver.auth.get_user = AsyncMock(return_value=user)
    queue = PlayerQueue(
        queue_id=QUEUE_ID, active=True, display_name="Queue", available=True, items=1
    )
    queue.current_item = item
    queue.current_index = 0
    queue.state = PlaybackState.IDLE
    queue.resume_pos = 1000
    controller._queue_data = {QUEUE_ID: PlayerQueueData(queue=queue, items=[item])}
    return controller


@pytest.mark.parametrize(
    ("item", "preferences", "expected"),
    [
        pytest.param(_book_item(paused_for=1800), {"rewind_on_resume": 30}, 970, id="fixed"),
        pytest.param(
            _book_item(paused_for=1800),
            {"rewind_on_resume": 30, "rewind_grows_with_pause": True},
            982,
            id="growing",
        ),
        pytest.param(_book_item(speed=2.0), {"rewind_on_resume": 30}, 940, id="scaled_by_speed"),
        pytest.param(_book_item(paused_for=10), {"rewind_on_resume": 30}, 1000, id="short_pause"),
        pytest.param(_book_item(paused_for=None), {"rewind_on_resume": 30}, 1000, id="no_time"),
        pytest.param(_book_item(), {}, 1000, id="off_by_default"),
        pytest.param(_book_item(), {"rewind_on_resume": "x"}, 1000, id="invalid_preference"),
        # not 0, which would start at the resume position
        pytest.param(_book_item(), {"rewind_on_resume": 2000}, 1, id="start_of_the_book"),
    ],
)
async def test_start_at_stored_progress_rewinds_once(
    item: QueueItem, preferences: dict[str, Any], expected: int
) -> None:
    """A start at the stored progress rewinds, a second start without a new pause does not."""
    controller = _controller(item, preferences)

    first = await controller._get_resume_position(item)
    second = await controller._get_resume_position(item)

    assert (first, second) == (expected, 1000)


@pytest.mark.parametrize(
    ("state", "expected"), [(PlaybackState.IDLE, 970), (PlaybackState.PLAYING, 1000)]
)
async def test_resume_of_the_queue_rewinds_unless_it_plays(
    state: PlaybackState, expected: int
) -> None:
    """A stopped queue rewinds its book, a restart of a playing one does not."""
    controller = _controller(_book_item(), {"rewind_on_resume": 30})
    queue = controller._queue_data[QUEUE_ID].queue
    queue.state = state
    queue.elapsed_time = 1000
    queue.elapsed_time_last_updated = utc().timestamp()
    controller.play_index = AsyncMock()  # type: ignore[method-assign]
    controller._check_player_permission = Mock()  # type: ignore[method-assign]
    player = controller.mass.players.get_player.return_value  # type: ignore[attr-defined]
    player.extra_data = {}

    await PlayerQueuesController.resume.__wrapped__(  # type: ignore[attr-defined]
        controller, QUEUE_ID, fade_in=False
    )

    controller.play_index.assert_awaited_once_with(QUEUE_ID, "item_1", expected, False)


@pytest.mark.parametrize("is_playing", [True, False])
def test_only_a_pause_or_stop_starts_a_rewind(is_playing: bool) -> None:
    """The time to rewind from is set when the book halts, and cleared while it plays."""
    item = _book_item()
    controller = _controller(item, {})
    assert isinstance(item.media_item, Audiobook)

    controller._record_play(
        controller._queue_data[QUEUE_ID].queue,
        controller._queue_data[QUEUE_ID],
        item,
        item.media_item,
        fully_played=False,
        seconds_played=1200,
        is_playing=is_playing,
    )

    left_at = item.media_item.resume_position_timestamp
    if is_playing:
        assert left_at is None
    else:
        assert left_at is not None
        assert utc() - left_at < timedelta(seconds=5)


@pytest.mark.parametrize(("start_item", "start_position"), [("1", None), (None, 600.0)])
async def test_an_explicit_start_does_not_rewind(
    start_item: str | None, start_position: float | None
) -> None:
    """A picked chapter or position plays from exactly there."""
    item = _book_item()
    controller = _controller(item, {"rewind_on_resume": 30})
    book = item.media_item
    assert isinstance(book, Audiobook)
    book.metadata.chapters = [MediaItemChapter(position=1, name="1", start=600)]
    resolver = MediaResolver.__new__(MediaResolver)
    resolver.logger = Mock()
    resolver.mass = controller.mass

    await resolver._resolve_media_items(book, start_item, start_position=start_position)

    assert await controller._get_resume_position(item) == 599


async def test_music_never_rewinds() -> None:
    """A track resumes where it was left."""
    item = _book_item()
    item.media_item = Track(
        item_id="track_1", provider="abs_1", name="Track", provider_mappings={MAPPING}
    )
    controller = _controller(item, {"rewind_on_resume": 30})

    assert await controller._rewind_on_resume(item, 100) == 100
