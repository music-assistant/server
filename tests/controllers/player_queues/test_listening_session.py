"""Tests that the wall-clock time audiobooks, podcasts and radio play is recorded as sessions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

QUEUE_ID = "queue_1"
# the start of a whole UTC hour
HOUR_START = 1_800_000_000
PROVIDER = "test--1"


def _mapping(item_id: str) -> set[ProviderMapping]:
    return {ProviderMapping(item_id=item_id, provider_domain="test", provider_instance=PROVIDER)}


def _episode(item_id: str) -> PodcastEpisode:
    return PodcastEpisode(
        item_id=item_id,
        provider=PROVIDER,
        name=item_id,
        duration=3600,
        position=1,
        podcast=ItemMapping(
            item_id="podcast_1", provider=PROVIDER, media_type=MediaType.PODCAST, name="Podcast"
        ),
        provider_mappings=_mapping(item_id),
    )


MEDIA_ITEMS: dict[str, Audiobook | PodcastEpisode | Radio | Track] = {
    "book_1": Audiobook(
        item_id="book_1",
        provider=PROVIDER,
        name="Book",
        duration=30000,
        provider_mappings=_mapping("book_1"),
    ),
    "episode_1": _episode("episode_1"),
    "episode_2": _episode("episode_2"),
    "radio_1": Radio(
        item_id="radio_1",
        provider=PROVIDER,
        name="Radio",
        provider_mappings=_mapping("radio_1"),
    ),
    "track_1": Track(
        item_id="track_1",
        provider=PROVIDER,
        name="Track",
        duration=300,
        provider_mappings=_mapping("track_1"),
    ),
}


def _controller(
    userid: str | None, served_item_ids: tuple[str, ...], episode_2_userid: str | None = None
) -> PlayerQueuesController:
    items = [
        QueueItem(
            queue_id=QUEUE_ID,
            queue_item_id=item_id,
            name=media_item.name,
            duration=media_item.duration,
            media_item=media_item,
            userid=episode_2_userid if item_id == "episode_2" and episode_2_userid else userid,
        )
        for item_id, media_item in MEDIA_ITEMS.items()
    ]
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    queue = PlayerQueue(
        queue_id=QUEUE_ID, active=True, display_name="Queue", available=True, items=len(items)
    )
    ctrl._queue_data = {
        QUEUE_ID: PlayerQueueData(
            queue=queue,
            items=items,
            served_item_ids=dict.fromkeys(served_item_ids),
        )
    }
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    ctrl.mass.create_task = asyncio.run
    ctrl.mass.music.mark_item_played = AsyncMock()
    ctrl.mass.music.database.upsert = AsyncMock()
    ctrl.mass.webserver.auth.get_user = AsyncMock(
        side_effect=lambda user_id: None if user_id == "deleted_user" else MagicMock()
    )
    return ctrl


def _play(
    ctrl: PlayerQueuesController,
    reports: tuple[tuple[int, PlaybackState, str, bool], ...],
) -> list[tuple[str, str, str, int, int]]:
    """
    Feed player reports as (clock offset, state, queue item, available).

    Returns the written sessions as (item_id, media_type, userid, start offset, seconds).
    """
    start = HOUR_START
    position = 0
    clock = Mock(return_value=start)
    with patch("music_assistant.controllers.player_queues.playback_tracker.time.time", clock):
        for offset, state, queue_item_id, available in reports:
            clock.return_value = start + offset
            # an offline player keeps reporting its last position
            position += available
            player = SimpleNamespace(
                player_id=QUEUE_ID,
                resolve_output_protocol=lambda queue_item_id=queue_item_id: SimpleNamespace(
                    current_media=SimpleNamespace(
                        source_id=QUEUE_ID, queue_item_id=queue_item_id, uri=None
                    )
                ),
                name="Queue",
                available=available,
                playback_state=state,
                corrected_elapsed_time=position,
                group_members=[],
                fake_paused=False,
            )
            ctrl._update_queue_from_player(player)  # type: ignore[arg-type]
    upsert = cast("Mock", ctrl.mass.music.database.upsert)
    return [
        (
            call.args[1]["item_id"],
            call.args[1]["media_type"],
            call.args[1]["userid"],
            round(call.args[1]["timestamp"] - start),
            call.args[1]["seconds"],
        )
        for call in upsert.call_args_list
    ]


@pytest.mark.parametrize(
    ("userid", "served_item_ids", "expected"),
    [
        (
            "user_1",
            ("book_1",),
            [
                (0, 31),
                (0, 45),
                (100, 30),
                (100, 65),
                (6000, 20),
                (6200, 40),
                (7190, 10),
                (7200, 15),
            ],
        ),
        (None, ("book_1",), []),
        ("deleted_user", ("book_1",), []),
        ("user_1", (), []),
    ],
)
def test_audiobook_playing_time_is_written_per_session(
    userid: str | None, served_item_ids: tuple[str, ...], expected: list[tuple[int, int]]
) -> None:
    """Only played and reported time counts, split per hour; a clock set back takes none off."""
    playing, paused = PlaybackState.PLAYING, PlaybackState.PAUSED
    sessions = _play(
        _controller(userid, served_item_ids),
        (
            (0, playing, "book_1", True),
            (10, playing, "book_1", True),
            (31, playing, "book_1", True),
            (45, paused, "book_1", True),
            (100, playing, "book_1", True),
            (130, playing, "book_1", True),
            # the player stopped reporting while playing and only reports again hours later
            (5000, paused, "book_1", True),
            (6000, playing, "book_1", True),
            # an offline player keeps reporting that it plays
            (6020, playing, "book_1", False),
            (6100, playing, "book_1", False),
            (6200, playing, "book_1", True),
            # the system clock is set back
            (6150, playing, "book_1", True),
            (6170, playing, "book_1", True),
            (6190, paused, "book_1", True),
            # a session ends at the full hour
            (7190, playing, "book_1", True),
            (7200, playing, "book_1", True),
            (7210, playing, "book_1", True),
            (7215, paused, "book_1", True),
            # a session without a second of playing is not written
            (7300, playing, "book_1", True),
            (7300, paused, "book_1", True),
        ),
    )

    assert [(start, seconds) for *_, start, seconds in sessions] == expected
    assert {session[:3] for session in sessions} <= {("book_1", "audiobook", "user_1")}


@pytest.mark.parametrize(
    ("episode_2_userid", "served_item_ids", "expected"),
    [
        (
            "user_1",
            tuple(MEDIA_ITEMS),
            [("podcast_1", "podcast", "user_1", 0, 40), ("radio_1", "radio", "user_1", 100, 25)],
        ),
        # the player names the second episode without having received its audio
        ("user_1", ("episode_1", "track_1"), [("podcast_1", "podcast", "user_1", 0, 20)]),
        (
            "user_2",
            tuple(MEDIA_ITEMS),
            [
                ("podcast_1", "podcast", "user_1", 0, 20),
                ("podcast_1", "podcast", "user_2", 20, 20),
                ("radio_1", "radio", "user_1", 100, 25),
            ],
        ),
    ],
)
def test_episodes_count_for_their_podcast_radio_for_itself_and_tracks_not_at_all(
    episode_2_userid: str,
    served_item_ids: tuple[str, ...],
    expected: list[tuple[str, str, str, int, int]],
) -> None:
    """Episodes of one podcast played in a row form one session per user who added them."""
    playing = PlaybackState.PLAYING
    sessions = _play(
        _controller("user_1", served_item_ids, episode_2_userid=episode_2_userid),
        (
            (0, playing, "episode_1", True),
            (20, playing, "episode_2", True),
            (40, playing, "track_1", True),
            (100, playing, "radio_1", True),
            (125, playing, "track_1", True),
        ),
    )

    assert sessions == expected
