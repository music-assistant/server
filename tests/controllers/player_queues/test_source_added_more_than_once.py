"""
Tests for a finite source added to a mix (a dynamic queue) more than once.

A playlist added once plays through once and then leaves the sources of the mix. A playlist added
more than once starts over once it has played through: its songs come back, but not while they are
still to play on the queue, nor within the duplicate gap after they played.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import QueueOption
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Playlist, ProviderMapping

from music_assistant.controllers.music.recency import RecencySnapshot

from .test_play_next_on_dynamic_queue import (
    NOW,
    _controller,
    _dynamic_playing_queue,
    _ids,
    _radio,
    _track,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType, Track

    from music_assistant.controllers.player_queues import PlayerQueuesController

HOUR = 3600
STATION = _radio("dyn")
STATION_TRACKS = [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
TOP_40 = Playlist(
    item_id="top40",
    provider="test",
    name="Top 40",
    provider_mappings={
        ProviderMapping(item_id="top40", provider_domain="test", provider_instance="test")
    },
)
TOP_40_TRACKS = [_track(f"t{i}", artist=f"Top{i}") for i in range(6)]


def _mix(sources: list[MediaItemType]) -> PlayerQueuesController:
    """
    Build a controller playing a mix of the given sources: the station, the Top 40 or both.

    :param sources: The sources of the mix, the Top 40 once for each time it was added.
    """
    ctrl = _controller(RecencySnapshot(now=NOW))
    queue = _dynamic_playing_queue(ctrl, STATION_TRACKS)
    ctrl.store_sources(queue, sources)
    ctrl.get_tracks_for_playback = AsyncMock(return_value=TOP_40_TRACKS)  # type: ignore[method-assign]
    return ctrl


def _set_plays(ctrl: PlayerQueuesController, played_at: dict[str, int]) -> None:
    """
    Make the play history hold the given songs.

    :param ctrl: The controller to set the play history of.
    :param played_at: The time each song played at, by its item id.
    """
    ctrl.mass.music.recency.snapshot = AsyncMock(  # type: ignore[method-assign]
        return_value=RecencySnapshot(
            now=NOW,
            song_ts={("test", item_id): timestamp for item_id, timestamp in played_at.items()},
        )
    )


async def test_a_playlist_added_twice_starts_over_once_played_through() -> None:
    """A playlist added twice stays in the mix once played through, and its songs come back."""
    ctrl = _mix([TOP_40, TOP_40])
    queue_data = ctrl._queue_data["q1"]

    # the first top-up takes all of its songs
    await ctrl._fill_dynamic_tracks("q1")

    assert sorted(_ids(ctrl)[1:]) == sorted(track.item_id for track in TOP_40_TRACKS)
    assert queue_data.source_items == [TOP_40, TOP_40]
    assert queue_data.retired_source_items == []

    # three of its songs played, the last of them within the duplicate gap (an hour); the fourth
    # plays now and the other two are still to play
    played = _ids(ctrl)[1:4]
    _set_plays(ctrl, {played[0]: NOW - 3 * HOUR, played[1]: NOW - 2 * HOUR, played[2]: NOW - 600})
    queue_data.queue.current_index = 4

    await ctrl._fill_dynamic_tracks("q1")

    assert sorted(_ids(ctrl)[7:]) == sorted(played[:2])
    assert queue_data.source_items == [TOP_40, TOP_40]


async def test_a_playlist_added_again_once_used_up_counts_as_added_twice() -> None:
    """A playlist added again while the songs of its first add are still to play is added twice."""
    ctrl = _mix([STATION])
    queue_data = ctrl._queue_data["q1"]
    # the first add hands out all of its songs, so it is used up
    await ctrl._handle_play_media("q1", TOP_40, QueueOption.ADD)
    assert queue_data.source_items == [STATION]
    assert queue_data.retired_source_items == [TOP_40]

    await ctrl._handle_play_media("q1", TOP_40, QueueOption.ADD)

    assert queue_data.source_items == [STATION, TOP_40, TOP_40]
    assert queue_data.retired_source_items == []


async def test_a_playlist_that_starts_over_plays_its_tracks_as_they_are_now() -> None:
    """A playlist that starts over brings in the songs it has now, not the ones it had."""
    ctrl = _mix([TOP_40, TOP_40])
    queue_data = ctrl._queue_data["q1"]
    await ctrl._fill_dynamic_tracks("q1")
    # all of its songs played long enough ago to come back, while the playlist changed a song
    _set_plays(ctrl, dict.fromkeys(_ids(ctrl)[1:], NOW - 3 * HOUR))
    queue_data.queue.current_index = len(queue_data.items) - 1
    dropped = _ids(ctrl)[1]
    new = _track("new", artist="New")
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        return_value=[track for track in TOP_40_TRACKS if track.item_id != dropped] + [new]
    )

    await ctrl._fill_dynamic_tracks("q1")

    added = _ids(ctrl)[7:]
    assert "new" in added
    assert dropped not in added


@pytest.mark.parametrize(
    "outcome",
    [[], MediaNotFoundError("playlist was deleted")],
    ids=["emptied", "removed"],
)
async def test_a_playlist_added_twice_that_has_no_tracks_when_it_starts_over_leaves_the_mix(
    outcome: list[Track] | Exception,
) -> None:
    """A playlist added twice that is emptied or gone by the time it starts over leaves the mix."""
    ctrl = _mix([STATION, TOP_40, TOP_40])
    queue_data = ctrl._queue_data["q1"]
    await ctrl._fill_dynamic_tracks("q1")
    assert queue_data.source_items == [STATION, TOP_40, TOP_40]

    async def _fetch(_media_item: MediaItemType) -> list[Track]:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    ctrl.get_tracks_for_playback = AsyncMock(side_effect=_fetch)  # type: ignore[method-assign]
    # the service the playlist is on is loaded, so its "not found" means it is gone
    ctrl.mass.get_provider = Mock(  # type: ignore[method-assign]
        return_value=Mock(available=True, instance_id="test")
    )
    queue_data.queue.current_index = len(queue_data.items) - 1

    await ctrl._fill_dynamic_tracks("q1")

    assert queue_data.source_items == [STATION]
    assert "q1" not in ctrl._managed_pool._materialized
