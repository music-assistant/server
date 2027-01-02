"""
Tests for where the items Autoplay adds sit in a queue.

Autoplay marks what it appends, and what the user picks plays before it: an add goes in front of
the first Autoplay item still to play, also on a shuffled queue, and a play next stays in front of
them. Repeat and switching Autoplay off remove the Autoplay items still to play, a move makes an
Autoplay item the user's, a move to the end stops in front of Autoplay's items, and shuffle keeps
the Autoplay items behind the user's own. The mark survives a saved queue, a snapshot and a
transfer. The queue tests drive the real ``play_media``, ``load``, ``set_shuffle``,
``set_repeat``, ``set_autoplay`` and the move commands against a bare controller: resolution and
playback are stubbed and the shuffle is a fixed reordering.
"""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import (
    MediaType,
    PlaybackState,
    PlayerType,
    QueueOption,
    RepeatMode,
)
from music_assistant_models.media_items import (
    Artist,
    ItemMapping,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.player_queues.autoplay import AutoplayMode
from music_assistant.controllers.player_queues.media_resolver import ArtistTracks, ResolvedItem
from music_assistant.controllers.player_queues.queue_loader import QueueLoaderMixin
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

MODULE = "music_assistant.controllers.player_queues.queue_loader"
# the queue as the user loaded it, its first track playing
ORIGINAL = ["A", "B", "C", "D", "E", "F", "G", "H"]


def _mappings(item_id: str) -> set[ProviderMapping]:
    """Build a single provider mapping on the 'test' provider."""
    return {ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")}


def _track(item_id: str) -> Track:
    """Build a playable Track on the 'test' provider."""
    return Track(
        item_id=item_id,
        provider="test",
        name=f"Track {item_id}",
        duration=60,
        artists=UniqueList(
            [ItemMapping(item_id="a", provider="test", name="A", media_type=MediaType.ARTIST)]
        ),
        provider_mappings=_mappings(item_id),
    )


def _playlist() -> Playlist:
    """Build the playlist a play command names; the stubbed resolver decides its tracks."""
    return Playlist(
        item_id="pl1", provider="test", name="Playlist", provider_mappings=_mappings("pl1")
    )


def _scramble(items: list[QueueItem], _count: int) -> list[QueueItem]:
    """Stand in for the shuffle: every second item first, then the others."""
    return [*items[1::2], *items[0::2]]


@pytest.fixture
def ctrl(monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    Build a bare controller with the queues "q1" and "q2", whose shuffle is a fixed reordering.

    Starting playback is stubbed: the queue only moves onto the item it was asked to play.
    """
    monkeypatch.setattr(random, "sample", _scramble)
    controller = bare_queue_controller()
    controller.logger = Mock()
    controller.mass = MagicMock()
    controller.mass.players.get_player = Mock(
        return_value=Mock(
            extra_data={},
            offline_by_power_control=False,
            fake_paused=False,
            type=PlayerType.PLAYER,
            active_group=None,
            synced_to=None,
        )
    )
    lock = MagicMock()
    lock.__aenter__ = AsyncMock(return_value=None)
    lock.__aexit__ = AsyncMock(return_value=None)
    controller.mass.players.get_group_and_player_lock = Mock(return_value=lock)
    controller.mass.players.get_playback_locks = Mock(return_value=lock)
    controller.signal_update = Mock()  # type: ignore[method-assign]
    controller.on_player_update = Mock()  # type: ignore[method-assign]
    controller.get_config_value = Mock(return_value=QueueOption.REPLACE.value)  # type: ignore[method-assign]
    controller._managed_pool = Mock()
    controller._smart_shuffle = Mock()
    controller._smart_shuffle.is_enabled = Mock(return_value=False)
    controller._media_resolver = Mock()
    controller._queue_data = {
        queue_id: PlayerQueueData(
            queue=PlayerQueue(
                queue_id=queue_id, active=True, display_name=queue_id, available=True, items=0
            )
        )
        for queue_id in ("q1", "q2")
    }

    async def _play_index(queue_id: str, index: int | str, *_args: Any) -> None:
        queue = controller._queue_data[queue_id].queue
        queue.current_index = index if isinstance(index, int) else None
        queue.current_item = controller.get_item(queue_id, index)

    controller.play_index = AsyncMock(side_effect=_play_index)  # type: ignore[method-assign]
    return controller


async def _play_media(ctrl: Any, item_ids: list[str], option: QueueOption) -> None:
    """Run a play command on queue "q1" for a playlist that holds the given tracks."""
    ctrl._media_resolver._resolve_media_items = AsyncMock(
        return_value=[ResolvedItem(_track(item_id)) for item_id in item_ids]
    )
    await ctrl.play_media("q1", _playlist(), option)


def _autoplay_items(item_ids: list[str]) -> list[QueueItem]:
    """Build queue items for the given tracks, marked as Autoplay's."""
    items = [QueueItem.from_media_item("q1", _track(item_id)) for item_id in item_ids]
    for item in items:
        item.added_by_autoplay = True
    return items


async def _autoplay(ctrl: Any, item_ids: list[str]) -> None:
    """Append the given tracks to queue "q1" as Autoplay does."""
    await ctrl.load(
        "q1", _autoplay_items(item_ids), insert_at_index=len(ctrl._queue_data["q1"].items)
    )


def _order(ctrl: Any, queue_id: str = "q1") -> list[str]:
    """Return the track ids of the queue's items, in queue order."""
    return [item.media_item.item_id for item in ctrl._queue_data[queue_id].items]


def _autoplay_ids(ctrl: Any, queue_id: str = "q1") -> list[str]:
    """Return the track ids of the queue's items that Autoplay added, in queue order."""
    return [
        item.media_item.item_id
        for item in ctrl._queue_data[queue_id].items
        if item.added_by_autoplay
    ]


def _queue_item_id(ctrl: Any, item_id: str) -> str:
    """Return the id of the item of queue "q1" that plays the given track."""
    queue_data: PlayerQueueData = ctrl._queue_data["q1"]
    return next(
        item.queue_item_id
        for item in queue_data.items
        if item.media_item and item.media_item.item_id == item_id
    )


async def test_autoplay_appends_behind_everything_and_marks_its_items(ctrl: Any) -> None:
    """Autoplay's items go at the end of the queue, marked as Autoplay's."""
    await _play_media(ctrl, ["A", "B"], QueueOption.REPLACE)
    items = [QueueItem.from_media_item("q1", _track(item_id)) for item_id in ("X", "Y")]

    await ctrl._append_autoplay_items("q1", items)

    assert _order(ctrl) == ["A", "B", "X", "Y"]
    assert _autoplay_ids(ctrl) == ["X", "Y"]


async def test_an_add_goes_in_front_of_the_autoplay_items(ctrl: Any) -> None:
    """What the user adds plays before what Autoplay picked, and is not marked as Autoplay's."""
    await _play_media(ctrl, ["A", "B", "C"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])

    await _play_media(ctrl, ["K", "L"], QueueOption.ADD)

    assert _order(ctrl) == ["A", "B", "C", "K", "L", "X", "Y"]
    assert _autoplay_ids(ctrl) == ["X", "Y"]


async def test_an_add_goes_behind_an_autoplay_item_the_player_holds(ctrl: Any) -> None:
    """An Autoplay item the player already holds stays; the add goes in front of the rest."""
    await _play_media(ctrl, ["A"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])
    queue = ctrl._queue_data["q1"].queue
    queue.state = PlaybackState.PLAYING
    queue.index_in_buffer = 1

    await _play_media(ctrl, ["K"], QueueOption.ADD)

    assert _order(ctrl) == ["A", "X", "K", "Y"]


async def test_an_add_while_an_autoplay_item_plays_goes_in_front_of_the_next_one(
    ctrl: Any,
) -> None:
    """While an Autoplay item plays, an add goes behind it and in front of the next one."""
    await _play_media(ctrl, ["A"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y", "Z"])
    ctrl._queue_data["q1"].queue.current_index = 1

    await _play_media(ctrl, ["K"], QueueOption.ADD)

    assert _order(ctrl) == ["A", "X", "K", "Y", "Z"]


async def test_an_add_to_a_shuffled_queue_mixes_in_front_of_the_autoplay_items(
    ctrl: Any,
) -> None:
    """An add mixes only among the user's own items, and shuffle off keeps Autoplay's behind."""
    await _play_media(ctrl, ORIGINAL, QueueOption.REPLACE)
    await ctrl.set_shuffle("q1", True)
    await _autoplay(ctrl, ["X", "Y"])

    await _play_media(ctrl, ["K", "L"], QueueOption.ADD)

    assert _order(ctrl)[-2:] == ["X", "Y"]
    assert sorted(_order(ctrl)[:-2]) == sorted([*ORIGINAL, "K", "L"])

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [*ORIGINAL, "K", "L", "X", "Y"]


async def test_a_play_next_goes_in_front_of_the_autoplay_items(ctrl: Any) -> None:
    """A play next lands right behind the playing item, so in front of Autoplay's items."""
    await _play_media(ctrl, ["A", "B"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])

    await _play_media(ctrl, ["K"], QueueOption.NEXT)

    assert _order(ctrl) == ["A", "K", "B", "X", "Y"]


@pytest.mark.parametrize("repeat_mode", [RepeatMode.ONE, RepeatMode.ALL])
async def test_repeat_removes_the_autoplay_items_still_to_play(
    ctrl: Any, repeat_mode: RepeatMode
) -> None:
    """Repeat removes Autoplay's items still to play; what played or the player holds stays."""
    await _play_media(ctrl, ["A"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X"])
    queue = ctrl._queue_data["q1"].queue
    # the user adds B while Autoplay's X plays
    queue.current_index = 1
    await _play_media(ctrl, ["B"], QueueOption.ADD)
    await _autoplay(ctrl, ["Y", "Z"])
    assert _order(ctrl) == ["A", "X", "B", "Y", "Z"]
    # the user's B plays with Autoplay's Y handed to the player
    queue.state = PlaybackState.PLAYING
    queue.current_index = 2
    queue.index_in_buffer = 3

    await ctrl.set_repeat("q1", repeat_mode)

    assert _order(ctrl) == ["A", "X", "B", "Y"]


async def test_repeat_keeps_the_autoplay_item_a_stopped_queue_is_on(ctrl: Any) -> None:
    """The current item of a stopped queue stays when it is Autoplay's; the ones behind it go."""
    await _play_media(ctrl, ["A"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])
    ctrl._queue_data["q1"].queue.current_index = 1

    await ctrl.set_repeat("q1", RepeatMode.ONE)

    assert _order(ctrl) == ["A", "X"]


async def test_a_moved_autoplay_item_becomes_the_users(ctrl: Any) -> None:
    """A move makes an Autoplay item the user's, so a later add goes behind it."""
    await _play_media(ctrl, ["A", "B"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])

    ctrl.move_item("q1", _queue_item_id(ctrl, "Y"), pos_shift=-1)
    await _play_media(ctrl, ["K"], QueueOption.ADD)

    assert _order(ctrl) == ["A", "B", "Y", "K", "X"]
    assert _autoplay_ids(ctrl) == ["X"]


async def test_a_move_to_the_end_goes_in_front_of_the_autoplay_items(ctrl: Any) -> None:
    """A move to the end puts the item behind the user's own items, in front of Autoplay's."""
    await _play_media(ctrl, ["A", "B", "C"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])

    ctrl.move_item_end("q1", _queue_item_id(ctrl, "B"))

    assert _order(ctrl) == ["A", "C", "B", "X", "Y"]
    assert _autoplay_ids(ctrl) == ["X", "Y"]


async def test_moving_an_autoplay_item_to_the_end_makes_it_the_users(ctrl: Any) -> None:
    """A move to the end makes an Autoplay item the user's, in front of the other Autoplay items."""
    await _play_media(ctrl, ["A"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y", "Z"])

    ctrl.move_item_end("q1", _queue_item_id(ctrl, "Z"))

    assert _order(ctrl) == ["A", "Z", "X", "Y"]
    assert _autoplay_ids(ctrl) == ["X", "Y"]


async def test_autoplay_off_removes_the_autoplay_items_still_to_play(ctrl: Any) -> None:
    """Switching Autoplay off removes its items still to play; what the player holds stays."""
    await _play_media(ctrl, ["A"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X"])
    queue = ctrl._queue_data["q1"].queue
    # the user adds B while Autoplay's X plays
    queue.current_index = 1
    await _play_media(ctrl, ["B"], QueueOption.ADD)
    await _autoplay(ctrl, ["Y", "Z"])
    # the user's B plays with Autoplay's Y handed to the player
    queue.state = PlaybackState.PLAYING
    queue.current_index = 2
    queue.index_in_buffer = 3

    ctrl.set_autoplay("q1", False)

    assert _order(ctrl) == ["A", "X", "B", "Y"]


async def test_shuffle_keeps_the_autoplay_items_behind_in_their_order(ctrl: Any) -> None:
    """Shuffle on mixes only the user's items; shuffle off restores the order before it."""
    await _play_media(ctrl, ORIGINAL, QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y", "Z"])

    await ctrl.set_shuffle("q1", True)

    assert _order(ctrl)[0] == "A"
    assert _order(ctrl)[1:-3] != ORIGINAL[1:]
    assert sorted(_order(ctrl)[1:-3]) == ORIGINAL[1:]
    assert _order(ctrl)[-3:] == ["X", "Y", "Z"]

    await ctrl.set_shuffle("q1", False)

    assert _order(ctrl) == [*ORIGINAL, "X", "Y", "Z"]


async def test_a_saved_queue_keeps_the_autoplay_mark(ctrl: Any) -> None:
    """The mark is saved with the queue, and an item saved without it reads as the user's."""
    await _play_media(ctrl, ["A", "B"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X"])
    queue_data = ctrl._queue_data["q1"]
    items_data = queue_data.items_to_cache()

    restored = PlayerQueueData.from_cache(queue_data.to_cache(), items_data)

    assert [item.added_by_autoplay for item in restored.items] == [False, False, True]

    for item_data in items_data:
        item_data.pop("added_by_autoplay")
    restored = PlayerQueueData.from_cache(queue_data.to_cache(), items_data)

    assert [item.added_by_autoplay for item in restored.items] == [False, False, False]


async def test_a_restored_snapshot_keeps_the_autoplay_mark(ctrl: Any) -> None:
    """A snapshot comes back with the Autoplay items still marked."""
    await _play_media(ctrl, ["A", "B"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])
    snapshot = ctrl.snapshot("q1")
    await _play_media(ctrl, ["K", "L"], QueueOption.REPLACE)

    await ctrl.restore("q1", snapshot)

    assert _order(ctrl) == ["A", "B", "X", "Y"]
    assert _autoplay_ids(ctrl) == ["X", "Y"]


async def test_a_transferred_queue_keeps_the_autoplay_mark(ctrl: Any) -> None:
    """A queue moved to another player keeps its Autoplay items marked."""
    await _play_media(ctrl, ["A", "B"], QueueOption.REPLACE)
    await _autoplay(ctrl, ["X", "Y"])

    await ctrl.transfer_queue("q1", "q2", auto_play=False)

    # the player "q2" holds the queue "q1" now
    assert ctrl.queue_id_for("q2") == "q1"
    assert _order(ctrl, "q1") == ["A", "B", "X", "Y"]
    assert _autoplay_ids(ctrl, "q1") == ["X", "Y"]
    assert _order(ctrl, ctrl.queue_id_for("q1")) == []


# --- what each refill marks ---


def _loader(*items: Any) -> Any:
    """Build a queue loader stand-in with Autoplay on, holding the given items."""
    loader = MagicMock()
    queue = SimpleNamespace(
        queue_id="q1",
        display_name="Queue",
        autoplay_enabled=True,
        current_index=0,
        index_in_buffer=None,
        items=len(items),
    )
    loader.get = MagicMock(return_value=queue)
    loader._queue_data = {
        "q1": SimpleNamespace(
            queue=queue,
            items=list(items),
            enqueued_media_items=[_track("seed")],
            source_items=[],
            keeps_order=False,
            userid=None,
        )
    }
    loader.load = AsyncMock()
    loader._append_autoplay_items = lambda queue_id, queue_items: (
        QueueLoaderMixin._append_autoplay_items(loader, queue_id, queue_items)
    )
    loader.mass.webserver.auth.get_user = AsyncMock()
    loader.mass.music.recency.snapshot = AsyncMock(return_value=MagicMock())
    return loader


def _loaded_marks(loader: Any) -> list[tuple[str, bool]]:
    """Return the media item id and Autoplay mark of each item the refill loaded."""
    return [
        (item.media_item.item_id, item.added_by_autoplay) for item in loader.load.await_args.args[1]
    ]


async def _without_dislikes(_mass: Any, _userid: Any, tracks: list[Track]) -> list[Track]:
    """Stand in for the dislike filter: keep every track."""
    return tracks


async def test_the_music_refill_marks_its_tracks() -> None:
    """The tracks of a music Autoplay mode are marked as Autoplay's."""
    loader = _loader()
    loader._autoplay.resolve_mode.return_value = AutoplayMode.LIBRARY
    loader._autoplay.get_library_tracks = AsyncMock(return_value=[_track("X"), _track("Y")])

    with (
        patch(f"{MODULE}.gate_tracks", side_effect=lambda tracks, *_args: tracks),
        patch(f"{MODULE}.without_disliked_tracks", side_effect=_without_dislikes),
    ):
        await QueueLoaderMixin._fill_autoplay_music_tracks(loader, "q1")

    assert _loaded_marks(loader) == [("X", True), ("Y", True)]


async def test_the_similar_artist_refill_marks_its_tracks() -> None:
    """The tracks of the similar artists mode are marked as Autoplay's."""
    loader = _loader()
    loader._autoplay.resolve_mode.return_value = AutoplayMode.SIMILAR_ARTISTS
    loader._fill_autoplay_similar_artist = lambda queue_id: (
        QueueLoaderMixin._fill_autoplay_similar_artist(loader, queue_id)
    )
    artist = Artist(
        item_id="ar1", provider="test", name="Artist", provider_mappings=_mappings("ar1")
    )
    loader._autoplay.get_similar_artists = AsyncMock(return_value=[artist])
    loader._media_resolver.resolve_artist_tracks = AsyncMock(
        return_value=ArtistTracks([_track("X")], plays_albums=False)
    )

    with patch(f"{MODULE}.without_disliked_tracks", side_effect=_without_dislikes):
        await QueueLoaderMixin._fill_autoplay_music_tracks(loader, "q1")

    assert _loaded_marks(loader) == [("X", True)]


async def test_the_next_episode_is_marked() -> None:
    """The episode Autoplay continues a podcast with is marked as Autoplay's."""
    podcast = Podcast(item_id="p1", provider="test", name="Show", provider_mappings=_mappings("p1"))
    episodes = [
        PodcastEpisode(
            item_id=f"ep{position}",
            provider="test",
            name=f"Episode {position}",
            provider_mappings=_mappings(f"ep{position}"),
            position=position,
            podcast=podcast,
        )
        for position in (1, 2)
    ]
    last_item = QueueItem.from_media_item("q1", episodes[0])
    loader = _loader(last_item)
    loader._media_resolver.get_next_podcast_episode = AsyncMock(return_value=episodes[1])

    await QueueLoaderMixin._fill_autoplay_next_in_series(loader, "q1", last_item)

    assert _loaded_marks(loader) == [("ep2", True)]


async def test_the_refill_of_a_dynamic_source_is_not_marked() -> None:
    """The tracks a dynamic source tops the queue up with are what the user chose to play."""
    loader = _loader()
    loader._managed_pool.fill = AsyncMock(return_value=[ResolvedItem(_track("X"))])

    await QueueLoaderMixin._fill_dynamic_tracks(loader, "q1")

    assert _loaded_marks(loader) == [("X", False)]
