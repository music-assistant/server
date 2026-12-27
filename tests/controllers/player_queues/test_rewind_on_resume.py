"""An audiobook or episode rewinds a little when it resumes, as its user prefers."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    MediaItemChapter,
    PodcastEpisode,
    ProviderMapping,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import CompareState, rewind_seconds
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


def _episode_item() -> QueueItem:
    item = _book_item()
    item.media_item = PodcastEpisode(
        item_id="episode_1",
        provider="abs_1",
        name="Episode",
        duration=5000,
        position=1,
        podcast=ItemMapping(
            item_id="podcast_1", provider="abs_1", name="Podcast", media_type=MediaType.PODCAST
        ),
        provider_mappings={MAPPING},
    )
    item.media_item.resume_position_timestamp = utc() - timedelta(hours=1)
    return item


def _compare_state(state: PlaybackState, item: QueueItem) -> CompareState:
    return CompareState(
        queue_id=QUEUE_ID,
        state=state,
        current_item_id=item.queue_item_id,
        next_item_id=None,
        current_item=item,
        elapsed_time=1200,
        last_playing_elapsed_time=1200,
        stream_title=None,
        codec_type=None,
        output_player_ids=None,
    )


def _controller(item: QueueItem, preferences: dict[str, Any]) -> PlayerQueuesController:
    controller = bare_queue_controller()
    controller.logger = Mock()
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
    ("paused_for", "speed", "preferences", "expected"),
    [
        pytest.param(1800, 1.0, {"rewind_on_resume": 30}, 970, id="fixed"),
        pytest.param(
            1800,
            1.0,
            {"rewind_on_resume": 30, "rewind_grows_with_pause": True},
            982,
            id="growing",
        ),
        pytest.param(3600, 2.0, {"rewind_on_resume": 30}, 940, id="scaled_by_speed"),
        pytest.param(10, 1.0, {"rewind_on_resume": 30}, 1000, id="short_pause"),
        pytest.param(None, 1.0, {"rewind_on_resume": 30}, 1000, id="no_time"),
        pytest.param(3600, 1.0, {}, 1000, id="off_by_default"),
        pytest.param(3600, 1.0, {"rewind_on_resume": "x"}, 1000, id="invalid_preference"),
        # not 0, which would start at the resume position
        pytest.param(3600, 1.0, {"rewind_on_resume": 2000}, 1, id="start_of_the_book"),
    ],
)
async def test_start_at_stored_progress_rewinds(
    paused_for: int | None, speed: float, preferences: dict[str, Any], expected: int
) -> None:
    """A start at the stored progress rewinds, also if the queue loaded the item before."""
    item = _book_item(paused_for, speed)
    controller = _controller(item, preferences)

    first = await controller._get_resume_position(item)
    second = await controller._get_resume_position(item)

    assert (first, second) == (expected, expected)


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


async def test_a_refused_start_rewinds_only_once() -> None:
    """A second try after the player refused to start begins at the same position."""
    controller = _controller(_book_item(), {"rewind_on_resume": 30})
    controller.mass.players.play_media = AsyncMock(  # type: ignore[method-assign]
        side_effect=PlayerCommandFailed("refused")
    )
    player = controller.mass.players.get_player.return_value  # type: ignore[attr-defined]
    player.extra_data = {}
    player.offline_by_power_control = False

    with patch.object(controller, "_load_item") as load_item:
        for _ in range(2):
            with pytest.raises(PlayerCommandFailed):
                await controller.resume(QUEUE_ID, fade_in=False)

    assert [call.kwargs["seek_position"] for call in load_item.await_args_list] == [970, 970]


async def test_a_seek_while_paused_does_not_rewind() -> None:
    """The position picked while paused is where the book resumes, also after a stop."""
    item = _book_item()
    controller = _controller(item, {"rewind_on_resume": 30})
    queue_data = controller._queue_data[QUEUE_ID]
    queue_data.queue.state = PlaybackState.PAUSED

    await controller._seek_in_file(queue_data.queue, AsyncMock(), 600)

    assert await controller._rewind_on_resume(item, queue_data.queue.resume_pos) == 600
    assert queue_data.items_cache_dirty


async def test_next_book_rewinds_at_the_speed_it_takes_over() -> None:
    """The next book plays at the speed of the current one, which its rewind is scaled by."""
    current, following = _book_item(speed=2.0), _book_item()
    current.queue_item_id = "item_0"
    controller = _controller(current, {"rewind_on_resume": 30})
    controller._queue_data[QUEUE_ID].items.append(following)

    with patch.object(controller, "_load_item") as load_item:
        await controller.load_next_queue_item(QUEUE_ID, "item_0")

    load_item.assert_awaited_once_with(following, seek_position=940)


@pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.PAUSED])
def test_only_a_pause_or_stop_starts_a_rewind(state: PlaybackState) -> None:
    """The time to rewind from is set when the book halts, and cleared once it plays."""
    item = _book_item()
    controller = _controller(item, {})
    queue_data = controller._queue_data[QUEUE_ID]
    queue_data.queue.state = state
    controller.mark_item_served(QUEUE_ID, item.queue_item_id)
    halted = state == PlaybackState.PAUSED

    controller._handle_playback_progress_report(
        queue_data.queue,
        _compare_state(PlaybackState.PLAYING if halted else PlaybackState.IDLE, item),
        _compare_state(state, item),
    )

    assert isinstance(item.media_item, Audiobook)
    left_at = item.media_item.resume_position_timestamp
    if halted:
        assert left_at is not None
        assert utc() - left_at < timedelta(seconds=5)
    else:
        assert left_at is None
    # saved with the queue, so it outlives a restart of the server
    assert queue_data.items_cache_dirty is halted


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


@pytest.mark.parametrize(("start_position", "expected"), [(None, 970), (600.0, 599)])
async def test_an_episode_rewinds_unless_started_at_a_position(
    start_position: float | None, expected: int
) -> None:
    """An episode rewinds from its stored progress, and plays a picked position from there."""
    item = _episode_item()
    controller = _controller(item, {"rewind_on_resume": 30})
    controller.mass.music.get_resume_position = AsyncMock(  # type: ignore[method-assign]
        return_value=(False, 1000500)
    )
    episode = item.media_item
    assert isinstance(episode, PodcastEpisode)
    resolver = MediaResolver.__new__(MediaResolver)
    resolver.logger = Mock()
    resolver.mass = controller.mass

    await resolver._resolve_media_items(episode, start_position=start_position)

    assert await controller._get_resume_position(item) == expected


async def test_music_never_rewinds() -> None:
    """A track resumes where it was left."""
    item = _book_item()
    item.media_item = Track(
        item_id="track_1", provider="abs_1", name="Track", provider_mappings={MAPPING}
    )
    controller = _controller(item, {"rewind_on_resume": 30})

    assert await controller._rewind_on_resume(item, 100) == 100
