"""
Tests for the sources of a mix (a dynamic queue) and the songs it mixes in from them.

Each song the mix adds comes from one of the queue's sources. A source the mix has used up leaves
the sources the mix picks from, but stays listed with the queue's sources for as long as the
current or an upcoming song comes from it.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import QueueOption
from music_assistant_models.media_items import Playlist, ProviderMapping

from music_assistant.controllers.music.recency import RecencySnapshot
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import played_from_album

from .test_play_next_on_dynamic_queue import (
    NOW,
    _add_tail,
    _album,
    _controller,
    _dynamic_playing_queue,
    _linear_playing_queue,
    _radio,
    _track,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import Album, ItemMapping, MediaItemType, Track

STATION = _radio("dyn")
STATION_TRACKS = [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
EMPTY_PLAYLIST = Playlist(
    item_id="empty",
    provider="test",
    name="Empty",
    provider_mappings={
        ProviderMapping(item_id="empty", provider_domain="test", provider_instance="test")
    },
)


def _mix(album: Album, album_tracks: list[Track]) -> PlayerQueuesController:
    """
    Build a controller playing a mix of a station, to which the given album can be added.

    :param album: The album the mix can be given.
    :param album_tracks: The tracks of the album.
    """
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    # the real update, which drops the used-up sources that no song to play comes from anymore
    del ctrl.signal_update
    _dynamic_playing_queue(ctrl, STATION_TRACKS)
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: list(album_tracks) if item is album else []
    )
    return ctrl


def _came_from(ctrl: PlayerQueuesController) -> dict[str, tuple[str | None, str | None] | None]:
    """Return the source uri and pinned item id of each song on the queue, None without a source."""
    return {
        item.media_item.item_id: (
            (item.origin.container.uri, item.origin.item_id)
            if item.origin and item.origin.container
            else None
        )
        for item in ctrl._queue_data["q1"].items
        if item.media_item
    }


def _source_uris(ctrl: PlayerQueuesController) -> list[str | None]:
    """Return the uris of the sources the queue lists."""
    return [source.uri for source in ctrl._queue_data["q1"].queue.sources]


def _start_on_the_item(ctrl: PlayerQueuesController) -> AsyncMock:
    """Return a stand-in for play_index that moves the queue onto the item, as a start does."""

    async def play_index(queue_id: str, index: int) -> None:
        ctrl._set_transitioning(queue_id, True)
        ctrl._queue_data[queue_id].queue.current_index = index
        ctrl.signal_update(queue_id)
        ctrl._set_transitioning(queue_id, False)

    return AsyncMock(side_effect=play_index)


async def test_the_songs_of_a_mix_come_from_its_sources() -> None:
    """The songs an added album and a refill mix in each come from the source they were picked from."""
    album = _album("alb")
    album_tracks = [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(30)]
    ctrl = _mix(album, album_tracks)

    await ctrl._handle_play_media("q1", album, QueueOption.ADD)
    await ctrl._fill_dynamic_tracks("q1")

    came_from = _came_from(ctrl)
    # the song that was playing before has no source to come from
    assert came_from.pop("current") is None
    # songs of both the album (a*) and the station (d*) are on the queue
    assert {item_id[0] for item_id in came_from} == {"a", "d"}
    assert came_from == {
        item_id: ((album if item_id[0] == "a" else STATION).uri, item_id) for item_id in came_from
    }


async def test_the_songs_of_a_new_mix_come_from_its_source() -> None:
    """The songs of the mix an added station starts each come from that station."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _linear_playing_queue(ctrl)
    _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(3)])
    ctrl.get_dynamic_source_tracks = AsyncMock(return_value=STATION_TRACKS)  # type: ignore[method-assign]

    await ctrl._handle_play_media("q1", STATION, QueueOption.ADD)

    came_from = _came_from(ctrl)
    assert came_from.pop("current") is None
    assert came_from
    assert came_from == {item_id: (STATION.uri, item_id) for item_id in came_from}


async def test_a_used_up_source_stays_listed_while_its_songs_are_to_play() -> None:
    """An album the mix has used up stays listed until the songs that come from it have played."""
    album = _album("alb")
    ctrl = _mix(album, [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(3)])
    queue_data = ctrl._queue_data["q1"]
    queue = queue_data.queue

    # the mix takes all three songs at once, which uses the album up
    await ctrl._handle_play_media("q1", album, QueueOption.ADD)

    assert album not in queue_data.source_items
    assert queue_data.retired_source_items == [album]
    assert _source_uris(ctrl) == [STATION.uri, album.uri]

    _add_tail(ctrl, [_track("next", artist="Next")])
    last_album_index = max(
        index
        for index, item in enumerate(queue_data.items)
        if item.media_item and item.media_item.item_id.startswith("a")
    )
    queue.current_index = last_album_index
    ctrl.signal_update("q1")
    assert _source_uris(ctrl) == [STATION.uri, album.uri]

    queue.current_index = last_album_index + 1
    ctrl.signal_update("q1")
    assert queue_data.retired_source_items == []
    assert _source_uris(ctrl) == [STATION.uri]


@pytest.mark.parametrize("option", [QueueOption.REPLACE, QueueOption.REPLACE_NEXT])
async def test_replacing_the_sources_drops_the_used_up_ones(option: QueueOption) -> None:
    """A play that replaces the sources of a mix drops the used-up ones, also while one plays."""
    album = _album("alb")
    ctrl = _mix(album, [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(3)])
    ctrl._cleanup_queue_audio_data = AsyncMock()  # type: ignore[method-assign]
    await ctrl._handle_play_media("q1", album, QueueOption.ADD)
    queue_data = ctrl._queue_data["q1"]
    # the player has moved on to a song of the used-up album
    queue_data.queue.current_index = queue_data.queue.index_in_buffer = next(
        index
        for index, item in enumerate(queue_data.items)
        if item.media_item and item.media_item.item_id.startswith("a")
    )
    other = _radio("other")

    await ctrl._handle_play_media("q1", other, option)

    assert queue_data.retired_source_items == []
    assert _source_uris(ctrl) == [other.uri]


async def test_a_new_mix_lists_the_source_its_first_songs_used_up() -> None:
    """A mix that replaces a queue longer than itself lists the album its first songs used up."""
    album = _album("alb")
    ctrl = _mix(album, [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(3)])
    # the real transition, which the used-up sources wait out
    del ctrl._set_transitioning
    ctrl._cleanup_queue_audio_data = AsyncMock()  # type: ignore[method-assign]
    ctrl.play_index = _start_on_the_item(ctrl)  # type: ignore[method-assign]
    queue_data = ctrl._queue_data["q1"]
    _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(40)])
    # the player is further into the old queue than the new mix is long
    queue_data.queue.current_index = queue_data.queue.index_in_buffer = 35
    media: list[MediaItemType | ItemMapping | str] = [STATION, album]

    await ctrl._handle_play_media("q1", media, QueueOption.REPLACE)

    assert len(queue_data.items) <= 35
    assert queue_data.queue.current_index == 0
    assert queue_data.retired_source_items == [album]
    assert _source_uris(ctrl) == [STATION.uri, album.uri]


async def test_an_update_while_a_new_mix_releases_the_old_audio_keeps_its_used_up_source() -> None:
    """An update on the old items, while a new mix takes their place, keeps its used-up album."""
    album = _album("alb")
    ctrl = _mix(album, [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(3)])
    del ctrl._set_transitioning
    # the player reports while the audio of the old items is released
    ctrl._cleanup_queue_audio_data = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda queue_id, *_args: ctrl.signal_update(queue_id)
    )
    queue_data = ctrl._queue_data["q1"]
    media: list[MediaItemType | ItemMapping | str] = [STATION, album]

    await ctrl._handle_play_media("q1", media, QueueOption.REPLACE)

    assert ctrl._cleanup_queue_audio_data.await_count == 1
    assert queue_data.retired_source_items == [album]
    assert _source_uris(ctrl) == [STATION.uri, album.uri]


async def test_clearing_the_queue_drops_the_used_up_sources() -> None:
    """A cleared queue lists no sources, the used-up ones included."""
    album = _album("alb")
    ctrl = _mix(album, [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(3)])
    await ctrl._handle_play_media("q1", album, QueueOption.ADD)

    ctrl._clear("q1", skip_stop=True)

    assert ctrl._queue_data["q1"].retired_source_items == []
    assert _source_uris(ctrl) == []


async def test_a_mix_that_played_to_its_end_drops_its_used_up_sources() -> None:
    """A mix that ended on a song of a used-up album no longer lists the album."""
    album = _album("alb")
    ctrl = _mix(album, [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(3)])
    await ctrl._handle_play_media("q1", album, QueueOption.ADD)
    queue_data = ctrl._queue_data["q1"]
    # the mix ends on a song of the album
    last_album = played_from_album(queue_data.items[-1])
    assert last_album is not None
    assert last_album.uri == album.uri

    ctrl.mark_ended("q1")

    assert queue_data.queue.current_index == len(queue_data.items) - 1
    assert queue_data.retired_source_items == []
    assert _source_uris(ctrl) == [STATION.uri]


async def test_a_refill_that_only_uses_up_a_source_drops_it() -> None:
    """A refill that picks nothing, but finds a playlist empty, drops it from the sources."""
    ctrl = _mix(_album("alb"), [])
    queue_data = ctrl._queue_data["q1"]
    ctrl.store_sources(queue_data.queue, [STATION, EMPTY_PLAYLIST])
    # the station has nothing to offer either
    ctrl.get_dynamic_source_tracks = AsyncMock(return_value=[])  # type: ignore[method-assign]

    await ctrl._fill_dynamic_tracks("q1")

    assert queue_data.source_items == [STATION]
    assert queue_data.retired_source_items == []
    assert _source_uris(ctrl) == [STATION.uri]


async def test_a_source_added_to_a_mix_that_brings_nothing_is_dropped() -> None:
    """A playlist added to a mix that turns out to be empty is not listed with its sources."""
    ctrl = _mix(_album("alb"), [])
    del ctrl._set_transitioning
    queue_data = ctrl._queue_data["q1"]

    await ctrl._handle_play_media("q1", EMPTY_PLAYLIST, QueueOption.ADD)

    assert queue_data.source_items == [STATION]
    assert queue_data.retired_source_items == []
    assert _source_uris(ctrl) == [STATION.uri]
