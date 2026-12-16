"""
Tests for queueing and loading a track its own service lists but can not play.

A playlist entry flagged to be looked up when it plays is enqueued although it is unavailable.
When the queue loads it, a playable copy of the same song in the library plays instead.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import ImageType, PlayerType, ProviderType, QueueOption
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    MediaItemImage,
    MediaItemMetadata,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.provider_access import PlaybackSources

QUEUE_ID = "queue-1"
IHEART = "iheartradio--abc"
SPOTIFY = "spotify--def"


def _allow(monkeypatch: pytest.MonkeyPatch, allowed: list[str] | None) -> None:
    """
    Let the playback user play from the given music sources.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param allowed: The music sources the playback user may use, None for all of them.
    """
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.queue_loader.playback_sources",
        AsyncMock(return_value=PlaybackSources(allowed, [])),
    )


@pytest.fixture(autouse=True)
def _playback_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the playback user play from every music source."""
    _allow(monkeypatch, None)


def _track(item_id: str, instance: str, *, available: bool = True) -> Track:
    """
    Build a track with an image, mapped to the given provider instance.

    :param item_id: The track's item id, also the id of its copy on the instance.
    :param instance: The provider instance of its copy; "library" maps it to Spotify.
    :param available: Whether its copy can be played.
    """
    copy_instance = SPOTIFY if instance == "library" else instance
    return Track(
        item_id=item_id,
        provider=instance,
        name="Song",
        duration=200,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=copy_instance.split("--", maxsplit=1)[0],
                provider_instance=copy_instance,
                available=available,
            )
        },
        metadata=MediaItemMetadata(
            images=UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB, path="http://images/song.jpg", provider=IHEART
                    )
                ]
            )
        ),
    )


def _playlist() -> Playlist:
    """Build a playlist of the iHeartRadio provider."""
    return Playlist(
        item_id="pl1",
        provider=IHEART,
        name="Weekly Mixtape",
        provider_mappings={
            ProviderMapping(item_id="pl1", provider_domain="iheartradio", provider_instance=IHEART)
        },
    )


def _play_controller(resolved: list[ResolvedItem]) -> Any:
    """
    Build a bare controller driving ``play_media`` on a single queue.

    :param resolved: The items the media resolver resolves any requested item to.
    """
    ctrl = PlayerQueuesController.__new__(PlayerQueuesController)
    ctrl.logger = Mock()
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player = Mock(
        return_value=Mock(extra_data={}, offline_by_power_control=False, type=PlayerType.PLAYER)
    )
    lock_cm = MagicMock()
    lock_cm.__aenter__ = AsyncMock(return_value=None)
    lock_cm.__aexit__ = AsyncMock(return_value=None)
    ctrl.mass.players.get_group_and_player_lock = Mock(return_value=lock_cm)
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.on_player_update = Mock()  # type: ignore[method-assign]
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    ctrl.get_config_value = Mock(return_value=QueueOption.REPLACE.value)  # type: ignore[method-assign]
    ctrl._managed_pool = Mock()
    ctrl._smart_shuffle = Mock()
    ctrl._smart_shuffle.is_enabled = Mock(return_value=False)
    ctrl._media_resolver = Mock()
    ctrl._media_resolver._resolve_media_items = AsyncMock(return_value=resolved)
    ctrl.mass.providers = []
    queue = PlayerQueue(queue_id=QUEUE_ID, active=True, display_name="Q1", available=True, items=0)
    ctrl._queue_data = {QUEUE_ID: PlayerQueueData(queue=queue)}
    return ctrl


def _load_controller(
    item: QueueItem, library_item: Track | None, library_match: Track | None
) -> PlayerQueuesController:
    """
    Build a bare controller whose queue holds the item.

    :param item: The item the queue holds.
    :param library_item: The library track the item's own copy is linked to, if any.
    :param library_match: The library copy of the same song, if any.
    """
    controller = PlayerQueuesController.__new__(PlayerQueuesController)
    controller.logger = MagicMock()
    controller._queue_data = {
        QUEUE_ID: PlayerQueueData(
            queue=PlayerQueue(
                queue_id=QUEUE_ID,
                active=True,
                display_name="Test queue",
                available=True,
                items=1,
            ),
            items=[item],
        )
    }
    mass = MagicMock()
    mass.music.get_library_item_by_prov_id = AsyncMock(return_value=library_item)
    mass.music.tracks.get_library_match = AsyncMock(return_value=library_match)
    mass.streams.audio.get_stream_details = AsyncMock(return_value=MagicMock(duration=None))
    # every music source is loaded
    mass.get_provider = Mock(
        side_effect=lambda instance_id, **_kwargs: SimpleNamespace(
            instance_id=instance_id, available=True, type=ProviderType.MUSIC
        )
    )
    # the stream selection itself says which copy may play
    mass.streams.audio.get_stream_candidates = StreamsAudio(mass).get_stream_candidates
    controller.mass = mass
    mass.player_queues = controller
    return controller


def _queue_item(track: Track) -> QueueItem:
    """Build a queue item holding the given track."""
    return QueueItem(
        queue_id=QUEUE_ID,
        queue_item_id="queue-item-1",
        name="Song",
        duration=200,
        media_item=track,
    )


def _queued_item_ids(ctrl: Any) -> list[str]:
    """Return the item ids of the tracks currently loaded in the queue."""
    return [
        item.media_item.item_id
        for item in ctrl._queue_data[QUEUE_ID].items
        if item.media_item is not None
    ]


async def test_a_flagged_unplayable_track_is_enqueued() -> None:
    """A playlist entry to look up when it plays is enqueued, an unflagged unplayable one is not."""
    ctrl = _play_controller(
        [
            ResolvedItem(_track("t1", IHEART, available=False), look_up_when_played=True),
            ResolvedItem(_track("t2", IHEART, available=False)),
            ResolvedItem(_track("t3", SPOTIFY)),
        ]
    )

    await ctrl.play_media(QUEUE_ID, _playlist(), QueueOption.REPLACE)

    assert _queued_item_ids(ctrl) == ["t1", "t3"]


async def test_only_unflagged_unplayable_tracks_find_nothing_to_play() -> None:
    """Unplayable tracks that are not flagged for a lookup leave nothing to enqueue."""
    ctrl = _play_controller([ResolvedItem(_track("t1", IHEART, available=False))])

    with pytest.raises(MediaNotFoundError) as err:
        await ctrl.play_media(QUEUE_ID, _playlist(), QueueOption.REPLACE)

    assert err.value.translation_key == "no_playable_items"
    assert _queued_item_ids(ctrl) == []


async def test_unplayable_track_loads_as_its_playable_library_copy() -> None:
    """A track its own service can not play is loaded as the library's playable copy."""
    item = _queue_item(_track("t1", IHEART, available=False))
    library_match = _track("5", "library")
    controller = _load_controller(item, library_item=None, library_match=library_match)

    await controller._load_item(item)

    assert item.media_item is not None
    assert (item.media_item.provider, item.media_item.item_id) == ("library", "5")
    get_library_match = cast("AsyncMock", controller.mass.music.tracks.get_library_match)
    get_library_match.assert_awaited_once()


async def test_library_copy_on_a_source_the_user_may_not_use_is_not_swapped_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A library copy only on a music source the playback user may not use is left alone."""
    _allow(monkeypatch, [IHEART])
    track = _track("t1", IHEART, available=False)
    item = _queue_item(track)
    controller = _load_controller(item, library_item=None, library_match=_track("5", "library"))

    await controller._load_item(item)

    assert item.media_item is track


async def test_unplayable_track_keeps_itself_when_the_library_copy_is_unavailable() -> None:
    """A library copy that can not play either is not swapped in."""
    track = _track("t1", IHEART, available=False)
    item = _queue_item(track)
    library_match = _track("5", "library", available=False)
    controller = _load_controller(item, library_item=None, library_match=library_match)

    await controller._load_item(item)

    assert item.media_item is track


async def test_linked_library_track_wins_over_a_library_match() -> None:
    """The library track the item's own copy is linked to is used without matching another."""
    item = _queue_item(_track("t1", IHEART, available=False))
    library_item = _track("7", "library")
    controller = _load_controller(
        item, library_item=library_item, library_match=_track("5", "library")
    )

    await controller._load_item(item)

    assert item.media_item is library_item
    get_library_match = cast("AsyncMock", controller.mass.music.tracks.get_library_match)
    get_library_match.assert_not_awaited()


async def test_playable_track_is_not_matched_in_the_library() -> None:
    """A track its own service can play is loaded without a library match."""
    track = _track("t1", SPOTIFY)
    item = _queue_item(track)
    controller = _load_controller(item, library_item=None, library_match=_track("5", "library"))

    await controller._load_item(item)

    assert item.media_item is track
    get_library_match = cast("AsyncMock", controller.mass.music.tracks.get_library_match)
    get_library_match.assert_not_awaited()
