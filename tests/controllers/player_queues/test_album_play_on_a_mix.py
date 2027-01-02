"""
Tests for which songs of an album play as part of it, with a mix (a dynamic queue) in play.

A song played from an album plays as part of it: on the album loudness, with an album play to
its credit. A song a mix picks from an album it was given is spread among the mix's other songs,
so it plays on its own, also once the queue is no longer a mix.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from music_assistant_models.enums import QueueOption
from music_assistant_models.media_items import Playlist, ProviderMapping

from music_assistant.controllers.music.recency import RecencySnapshot
from music_assistant.controllers.player_queues.helpers import origin_for, played_from_album
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem

from .test_play_next_on_dynamic_queue import (
    NOW,
    _album,
    _controller,
    _dynamic_playing_queue,
    _linear_playing_queue,
    _radio,
    _track,
)

if TYPE_CHECKING:
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.player_queues import PlayerQueuesController

ALBUM = _album("alb")
ALBUM_TRACKS = [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(30)]


def _queue(*, mix: bool) -> PlayerQueuesController:
    """
    Build a controller whose playing queue can be given the album.

    :param mix: Make the queue a mix of a station, rather than a queue without a mix.
    """
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    if mix:
        _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    else:
        _linear_playing_queue(ctrl)
    # the mix picks from the album's tracks
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: list(ALBUM_TRACKS) if item is ALBUM else []
    )
    # played on its own, the album resolves to its tracks, each played from the album
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item, *_args, **_kwargs: [
            ResolvedItem(track, origin_for(item, track)) for track in ALBUM_TRACKS[:5]
        ]
    )
    return ctrl


def _album_songs(ctrl: PlayerQueuesController) -> list[QueueItem]:
    """Return the queue's songs that come from the album, in play order."""
    items = ctrl._queue_data["q1"].items
    return [item for item in items if (album := played_from_album(item)) and album.uri == ALBUM.uri]


def _play(ctrl: PlayerQueuesController, song: QueueItem) -> None:
    """Let the player play the given song of the queue."""
    queue = ctrl._queue_data["q1"].queue
    queue.current_index = queue.index_in_buffer = ctrl._queue_data["q1"].items.index(song)


def _credits(ctrl: PlayerQueuesController, songs: list[QueueItem]) -> list[str | None]:
    """Let the songs play to their end in turn and return the album uri each one credits."""
    queue_data = ctrl._queue_data["q1"]
    return [
        credit.uri if (credit := ctrl._claim_album_credit(queue_data, song)) else None
        for song in songs
    ]


async def test_the_songs_a_mix_picks_from_an_album_play_on_their_own() -> None:
    """The album songs a mix spreads through itself get their own loudness and no album play."""
    ctrl = _queue(mix=True)

    await ctrl._handle_play_media("q1", ALBUM, QueueOption.ADD)

    songs = _album_songs(ctrl)
    assert songs
    assert not any(ctrl._plays_as_album_track(song) for song in songs)
    assert _credits(ctrl, songs) == [None] * len(songs)


async def test_an_album_picked_to_play_next_on_a_mix_plays_as_an_album() -> None:
    """An album picked to play next keeps the album loudness and its album play on a mix."""
    ctrl = _queue(mix=True)

    await ctrl._handle_play_media("q1", ALBUM, QueueOption.NEXT)
    # the mix tops itself up while the album plays
    await ctrl._fill_dynamic_tracks("q1")

    songs = _album_songs(ctrl)
    assert [song.media_item.item_id for song in songs if song.media_item] == [
        track.item_id for track in ALBUM_TRACKS[:5]
    ]
    assert all(ctrl._plays_as_album_track(song) for song in songs)
    assert _credits(ctrl, songs) == [ALBUM.uri, None, None, None, None]


async def test_an_album_on_a_queue_without_a_mix_plays_as_an_album() -> None:
    """A queue without a mix plays an added album as an album, as it always did."""
    ctrl = _queue(mix=False)

    await ctrl._handle_play_media("q1", ALBUM, QueueOption.ADD)

    songs = _album_songs(ctrl)
    assert len(songs) == 5
    assert not ctrl._queue_data["q1"].play_next_item_ids
    assert all(ctrl._plays_as_album_track(song) for song in songs)
    assert _credits(ctrl, songs) == [ALBUM.uri, None, None, None, None]


async def test_the_album_song_that_plays_stays_picked_when_more_is_picked_to_play_next() -> None:
    """The album song that plays keeps its album loudness and credit when more is picked next."""
    ctrl = _queue(mix=True)
    await ctrl._handle_play_media("q1", ALBUM, QueueOption.NEXT)
    queue_data = ctrl._queue_data["q1"]
    songs = _album_songs(ctrl)
    _play(ctrl, songs[0])
    wish = _track("wish", artist="Wish")
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        return_value=[ResolvedItem(wish)]
    )

    await ctrl._handle_play_media("q1", wish, QueueOption.NEXT)

    # the new pick plays right behind the album song that plays
    assert [item.media_item.item_id for item in queue_data.items if item.media_item] == [
        "current",
        "a0",
        "wish",
        "a1",
        "a2",
        "a3",
        "a4",
    ]
    assert all(ctrl._plays_as_album_track(song) for song in songs)
    assert _credits(ctrl, songs) == [ALBUM.uri, None, None, None, None]


async def test_a_mixed_in_album_song_plays_on_its_own_once_the_mix_is_replaced() -> None:
    """The album song a mix picked keeps playing on its own when a playlist replaces the mix."""
    ctrl = _queue(mix=True)
    await ctrl._handle_play_media("q1", ALBUM, QueueOption.ADD)
    song = _album_songs(ctrl)[0]
    _play(ctrl, song)
    playlist = Playlist(
        item_id="pl",
        provider="test",
        name="Playlist",
        provider_mappings={
            ProviderMapping(item_id="pl", provider_domain="test", provider_instance="test")
        },
    )
    playlist_tracks = [_track(f"p{i}", artist=f"PlArtist{i}") for i in range(3)]
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item, *_args, **_kwargs: [
            ResolvedItem(track, origin_for(item, track)) for track in playlist_tracks
        ]
    )

    await ctrl._handle_play_media("q1", playlist, QueueOption.REPLACE_NEXT)

    queue_data = ctrl._queue_data["q1"]
    assert not queue_data.queue.is_dynamic
    assert queue_data.items.index(song) == queue_data.queue.current_index
    assert not ctrl._plays_as_album_track(song)
    assert _credits(ctrl, [song]) == [None]


async def test_the_album_song_that_plays_when_the_queue_becomes_a_mix_plays_as_an_album() -> None:
    """The album song that plays when a station turns the queue into a mix keeps its album play."""
    ctrl = _queue(mix=False)
    await ctrl._handle_play_media("q1", ALBUM, QueueOption.ADD)
    song = _album_songs(ctrl)[0]
    _play(ctrl, song)
    ctrl.get_dynamic_source_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
    )

    await ctrl._handle_play_media("q1", _radio("dyn"), QueueOption.ADD)

    queue_data = ctrl._queue_data["q1"]
    assert queue_data.queue.is_dynamic
    assert queue_data.items.index(song) == queue_data.queue.current_index
    assert ctrl._plays_as_album_track(song)
    assert _credits(ctrl, [song]) == [ALBUM.uri]
