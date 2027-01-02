"""Tests for playing a folder of playlists, which plays like all of its playlists together."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

from music_assistant_models.enums import PlaybackState, QueueOption
from music_assistant_models.errors import ProviderUnavailableError
from music_assistant_models.media_items import MediaCollection, Playlist, UniqueList
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.music.recency import RecencySnapshot
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.state import PlayerQueueData

from .test_play_next_on_dynamic_queue import (
    NOW,
    _controller,
    _dynamic_playing_queue,
    _ids,
    _track,
)

PUNK, OFFLINE, ROCK = (
    Playlist(item_id=name, provider="library", name=name, provider_mappings=set())
    for name in ("punk", "offline", "rock")
)


def _folder(
    name: str, *items: Playlist | MediaCollection[Any]
) -> MediaCollection[Playlist | MediaCollection[Playlist]]:
    return MediaCollection[Playlist | MediaCollection[Playlist]](
        item_id=f"playlist___account___{name}",
        provider="library",
        name=name,
        provider_mappings=set(),
        items=UniqueList(items),
    )


# a playlist can be in a folder and its subfolder
FOLDER = _folder("Rock", _folder("Rock/Punk", PUNK, OFFLINE), ROCK, PUNK)


async def test_folder_plays_all_of_its_playlists() -> None:
    """The playlists play in order, subfolders included, without one that can not be reached."""
    ctrl = _controller(RecencySnapshot(now=NOW))
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=0,
        state=PlaybackState.IDLE,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            [ResolvedItem(_track("punk_1"))],
            ProviderUnavailableError("offline"),
            [ResolvedItem(_track("rock_1"))],
        ]
    )

    await ctrl._handle_play_media("q1", FOLDER, QueueOption.REPLACE)

    assert _ids(ctrl) == ["punk_1", "rock_1"]
    # kept as sources, for when the queue becomes a mix later
    assert ctrl._queue_data["q1"].source_items == [PUNK, ROCK]


async def test_folder_added_to_a_mix_feeds_it_with_its_playlists() -> None:
    """A mix gets the playlists as sources, as it takes no tracks from a folder."""
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    tracks = {
        PUNK: [_track(f"punk_{i}", artist=f"Punk{i}") for i in range(20)],
        ROCK: [_track(f"rock_{i}", artist=f"Rock{i}") for i in range(20)],
    }
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: tracks.get(item, [])
    )

    await ctrl._handle_play_media("q1", _folder("Rock", PUNK, ROCK), QueueOption.ADD)

    assert ctrl._queue_data["q1"].source_items[1:] == [PUNK, ROCK]
    assert {x.split("_")[0] for x in _ids(ctrl)} >= {"punk", "rock"}


async def test_folder_on_a_grouped_player_follows_the_playlist_default() -> None:
    """A request without an option uses the one for playlists, like on a player of its own."""
    ctrl = _controller(RecencySnapshot(now=NOW))
    options = {"playlist": "play", "collection": "replace"}
    ctrl.get_config_value = Mock(  # type: ignore[method-assign]
        side_effect=lambda key, **_: options[key.removeprefix("default_enqueue_option_")]
    )

    assert await ctrl._get_default_play_option(FOLDER, "player") == QueueOption.PLAY
