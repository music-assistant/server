"""
Tests for ``QueueOption.NEXT`` ("Play next") and ``QueueOption.ADD`` on a dynamic (managed-pool) queue.

These exercise ``QueueLoaderMixin._handle_play_media`` end-to-end against a bare controller
instance wired to a real ``ManagedPool``, mirroring ``test_user_initiated_plays`` and
``test_enqueue_options``. On a dynamic queue, a NEXT of a finite item must be carved out of the
pool: its tracks are inserted literally after the buffered index, as a block in their own order,
instead of the item being folded into the pool as a source (which would place its tracks at random
positions and subject them to the pool's recency gate). Control tests prove the linear
(non-dynamic) path does the same, for a single track and for several tracks under shuffle.
Further tests prove an ADD keeps feeding the pool without dropping any upcoming item, that the
play-next picks stay in front of what is mixed in later, and that the enqueue transitioning a
queue to dynamic plays the track exactly once.
"""

from __future__ import annotations

import math
import random
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, PlayerType, QueueOption
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import Album, ItemMapping, ProviderMapping, Radio, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.music.recency import RecencySnapshot, RecencyWindows
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.constants import MANAGED_POOL_TARGET
from music_assistant.controllers.player_queues.managed_pool import ManagedPool
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

NOW = 1_000_000
DAY = 86_400
WINDOWS = RecencyWindows(song_seconds=DAY, artist_seconds=None, duplicate_gap_seconds=3600)


def _track(item_id: str, artist: str = "A") -> Track:
    """Build a playable Track on the 'test' provider."""
    return Track(
        item_id=item_id,
        provider="test",
        name=f"Track {item_id}",
        duration=60,
        artists=UniqueList(
            [ItemMapping(item_id=artist, provider="test", name=artist, media_type=MediaType.ARTIST)]
        ),
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _radio(item_id: str) -> Radio:
    """Build a dynamic Radio source on the 'test' provider."""
    return Radio(
        item_id=item_id,
        provider="test",
        name=f"Radio {item_id}",
        is_dynamic=True,
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _album(item_id: str) -> Album:
    """Build an Album on the 'test' provider (a container that feeds the pool as a source)."""
    return Album(
        item_id=item_id,
        provider="test",
        name=f"Album {item_id}",
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _queue_item(queue_id: str, track: Track) -> QueueItem:
    """Build a queue item wrapping the given track."""
    return QueueItem(
        queue_id=queue_id,
        queue_item_id=track.item_id,
        name=track.name,
        duration=60,
        media_item=track,
    )


def _controller(snapshot: RecencySnapshot) -> PlayerQueuesController:
    """Build a bare controller wired to drive ``_handle_play_media`` with a real ``ManagedPool``."""
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    ctrl.mass = MagicMock()
    ctrl.mass.music.recency.snapshot = AsyncMock(return_value=snapshot)
    ctrl.mass.players.get_player = Mock(return_value=Mock(extra_data={}))
    lock_cm = MagicMock()
    lock_cm.__aenter__ = AsyncMock(return_value=None)
    lock_cm.__aexit__ = AsyncMock(return_value=None)
    ctrl.mass.players.get_group_and_player_lock = Mock(return_value=lock_cm)
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.on_player_update = Mock()  # type: ignore[method-assign]
    ctrl._set_transitioning = Mock()  # type: ignore[method-assign]
    ctrl.get_next_item = Mock(return_value=None)  # type: ignore[method-assign]
    ctrl.recency_windows = Mock(return_value=WINDOWS)  # type: ignore[method-assign]
    ctrl._smart_shuffle = Mock()
    ctrl._smart_shuffle.is_enabled = Mock(return_value=True)
    ctrl._smart_shuffle.windows = Mock(return_value=WINDOWS)
    ctrl._smart_shuffle.arrange = AsyncMock(side_effect=lambda _queue, items, **_kw: list(items))
    ctrl._managed_pool = ManagedPool(ctrl)
    ctrl.play_index = AsyncMock()  # type: ignore[method-assign]
    # a carved-out NEXT track is expanded through the media resolver like on a linear queue;
    # a bare track resolves to just itself
    ctrl._media_resolver = Mock()
    ctrl._media_resolver._resolve_media_items = AsyncMock(
        side_effect=lambda item, *_args, **_kwargs: [ResolvedItem(item)]
    )
    return ctrl


def _dynamic_playing_queue(
    ctrl: PlayerQueuesController, dynamic_candidates: list[Track]
) -> PlayerQueue:
    """Set up a playing dynamic queue: current item at index 0, fed by one dynamic radio source."""
    current = _track("current", artist="Cur")
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=1,
        state=PlaybackState.PLAYING,
        current_index=0,
        index_in_buffer=0,
        shuffle_enabled=True,
        is_dynamic=True,
    )
    ctrl._queue_data = {
        "q1": PlayerQueueData(
            queue=queue,
            items=[_queue_item("q1", current)],
            source_items=[_radio("dyn")],
        )
    }
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    ctrl.get_dynamic_source_tracks = AsyncMock(return_value=dynamic_candidates)  # type: ignore[method-assign]
    # a bare track source materializes to just itself
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: [item] if isinstance(item, Track) else []
    )
    return queue


def _linear_playing_queue(ctrl: PlayerQueuesController) -> PlayerQueue:
    """Set up a playing linear queue without sources: current item at index 0, unshuffled."""
    queue = _dynamic_playing_queue(ctrl, [])
    queue.is_dynamic = False
    queue.shuffle_enabled = False
    ctrl._queue_data["q1"].source_items = []
    return queue


def _add_tail(ctrl: PlayerQueuesController, tracks: list[Track]) -> list[str]:
    """Append upcoming items for the given tracks to the queue and return their item ids."""
    queue_data = ctrl._queue_data["q1"]
    queue_data.items += [_queue_item("q1", track) for track in tracks]
    queue_data.queue.items = len(queue_data.items)
    return [track.item_id for track in tracks]


def _ids(ctrl: PlayerQueuesController) -> list[str]:
    """Return the item ids of the tracks in the queue, in play order."""
    return [item.media_item.item_id for item in ctrl._queue_data["q1"].items if item.media_item]


async def test_play_next_on_dynamic_queue_places_track_next() -> None:
    """NEXT of a track on a dynamic queue inserts it directly after the buffered index."""
    random.seed(4)
    snapshot = RecencySnapshot(now=NOW)  # nothing played recently
    ctrl = _controller(snapshot)
    dynamic_candidates = [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
    _dynamic_playing_queue(ctrl, dynamic_candidates)
    wish = _track("wish", artist="Wish")

    await ctrl._handle_play_media("q1", wish, QueueOption.NEXT)

    items = ctrl._queue_data["q1"].items
    ids = [item.media_item.item_id for item in items if item.media_item is not None]
    # inserted right after the buffered index; no source changed so the tail stays untouched
    assert ids == ["current", "wish"], f"expected only ['current', 'wish'], got: {ids}"
    assert wish not in ctrl._queue_data["q1"].source_items


async def test_play_next_on_dynamic_queue_allows_recently_played_track() -> None:
    """NEXT of a track heard within the recency window still gets enqueued on a dynamic queue."""
    random.seed(4)
    replay = _track("replay", artist="Replay")
    # played 2 hours ago, well within the 1-day song window
    snapshot = RecencySnapshot(now=NOW, song_ts={("test", "replay"): NOW - 2 * 3600})
    ctrl = _controller(snapshot)
    dynamic_candidates = [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
    _dynamic_playing_queue(ctrl, dynamic_candidates)

    await ctrl._handle_play_media("q1", replay, QueueOption.NEXT)

    items = ctrl._queue_data["q1"].items
    ids = [item.media_item.item_id for item in items if item.media_item is not None]
    assert ids[1] == "replay", f"expected 'replay' at index 1, got: {ids}"


async def test_play_next_on_linear_queue_inserts_after_current() -> None:
    """Control: NEXT of a track on a non-dynamic queue already inserts it right after current."""
    random.seed(4)
    snapshot = RecencySnapshot(now=NOW, song_ts={("test", "wish"): NOW - 2 * 3600})
    ctrl = _controller(snapshot)
    tail = [_track(f"t{i}", artist=f"Artist{i}") for i in range(5)]
    current = _track("current", artist="Cur")
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=6,
        state=PlaybackState.PLAYING,
        current_index=0,
        index_in_buffer=0,
        shuffle_enabled=True,
        is_dynamic=False,
    )
    ctrl._queue_data = {
        "q1": PlayerQueueData(
            queue=queue,
            items=[_queue_item("q1", current)] + [_queue_item("q1", t) for t in tail],
            source_items=[],
        )
    }
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    wish = _track("wish", artist="Wish")
    ctrl._media_resolver = Mock()
    ctrl._media_resolver._resolve_media_items = AsyncMock(return_value=[ResolvedItem(wish)])

    await ctrl._handle_play_media("q1", wish, QueueOption.NEXT)

    items = ctrl._queue_data["q1"].items
    ids = [item.media_item.item_id for item in items if item.media_item is not None]
    assert ids[0] == "current"
    assert ids[1] == "wish", f"expected 'wish' at index 1: {ids}"


async def test_play_next_of_several_tracks_on_a_shuffled_linear_queue_keeps_their_order() -> None:
    """NEXT of a list of tracks on a shuffled linear queue plays them next, in the given order."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    queue = _linear_playing_queue(ctrl)
    queue.shuffle_enabled = True
    tail_ids = _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(5)])
    # a shuffle of the inserted items would show up as a reversed order
    ctrl._smart_shuffle.arrange = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda _queue, items, **_kw: list(reversed(items))
    )
    wishes = [_track(f"w{i}", artist=f"Wish{i}") for i in range(5)]

    await ctrl._handle_play_media("q1", list(wishes), QueueOption.NEXT)

    queue_data = ctrl._queue_data["q1"]
    assert _ids(ctrl) == ["current", *(track.item_id for track in wishes), *tail_ids]
    assert queue_data.play_next_item_ids == {item.queue_item_id for item in queue_data.items[1:6]}
    assert queue.shuffle_enabled


async def test_add_track_on_dynamic_queue_feeds_pool_without_a_rebuild() -> None:
    """ADD of a track on a dynamic queue feeds it to the pool as a source, not as a play-next pick."""
    random.seed(4)
    snapshot = RecencySnapshot(now=NOW)
    ctrl = _controller(snapshot)
    dynamic_candidates = [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
    _dynamic_playing_queue(ctrl, dynamic_candidates)
    seed = _track("seed", artist="Seed")

    await ctrl._handle_play_media("q1", seed, QueueOption.ADD)

    # the pool dispatched the track as its source's share; the other sources were not fetched
    # (a one-shot track source is retired from source_items right after dispatch)
    assert _ids(ctrl) == ["current", "seed"]
    cast("AsyncMock", ctrl.get_dynamic_source_tracks).assert_not_awaited()
    assert seed not in ctrl._queue_data["q1"].source_items
    assert not ctrl._queue_data["q1"].play_next_item_ids


async def test_play_next_album_on_dynamic_queue_plays_it_next_as_a_block() -> None:
    """NEXT of an album on a dynamic queue puts its tracks right after current, in album order."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    tail_ids = _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(10)])
    # a shuffle of the inserted items would show up as a reversed order
    ctrl._smart_shuffle.arrange = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda _queue, items, **_kw: list(reversed(items))
    )
    album = _album("alb")
    album_tracks = [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(5)]
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        return_value=[ResolvedItem(track) for track in album_tracks]
    )

    await ctrl._handle_play_media("q1", album, QueueOption.NEXT)

    queue_data = ctrl._queue_data["q1"]
    assert _ids(ctrl) == ["current", *(track.item_id for track in album_tracks), *tail_ids]
    assert album not in queue_data.source_items
    cast("AsyncMock", ctrl.get_dynamic_source_tracks).assert_not_awaited()
    assert queue_data.queue.is_dynamic


async def test_two_adds_on_dynamic_queue_keep_both_tracks_and_the_tail() -> None:
    """A second ADD on a dynamic queue keeps the first added track and every upcoming item."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    tail_ids = _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(10)])

    await ctrl._handle_play_media("q1", _track("A", artist="ArtA"), QueueOption.ADD)
    await ctrl._handle_play_media("q1", _track("B", artist="ArtB"), QueueOption.ADD)

    ids = _ids(ctrl)
    assert ids[0] == "current"
    assert sorted(ids) == sorted(["current", *tail_ids, "A", "B"])
    assert [item_id for item_id in ids if item_id in tail_ids] == tail_ids


async def test_add_on_dynamic_queue_goes_behind_a_play_next_pick() -> None:
    """What an ADD mixes in lands behind a play-next pick, which keeps playing next."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    tail_ids = _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(3)])
    album = _album("alb")
    album_tracks = [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(10)]
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: list(album_tracks) if item is album else []
    )

    await ctrl._handle_play_media("q1", _track("wish", artist="Wish"), QueueOption.NEXT)
    await ctrl._handle_play_media("q1", album, QueueOption.ADD)

    ids = _ids(ctrl)
    album_ids = [track.item_id for track in album_tracks]
    assert ids[:2] == ["current", "wish"]
    assert [item_id for item_id in ids if item_id in album_ids] == album_ids
    assert [item_id for item_id in ids if item_id in tail_ids] == tail_ids


async def test_add_album_on_dynamic_queue_mixes_its_share_into_the_tail() -> None:
    """ADD of an album on a dynamic queue mixes its share into the tail, fetching only the album."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    tail_ids = _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(10)])
    album = _album("alb")
    album_tracks = [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(30)]
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: list(album_tracks) if item is album else []
    )

    await ctrl._handle_play_media("q1", album, QueueOption.ADD)

    ids = _ids(ctrl)
    added = [item_id for item_id in ids if item_id.startswith("a")]
    # next to the Endless Mix the album's share is half of the pool target, in its own order
    assert added == [track.item_id for track in album_tracks][: math.ceil(MANAGED_POOL_TARGET / 2)]
    assert ids[0] == "current"
    assert [item_id for item_id in ids if item_id in tail_ids] == tail_ids
    # mixed in among the upcoming items rather than appended behind them
    assert ids.index(added[0]) < ids.index(tail_ids[-1])
    assert album in ctrl._queue_data["q1"].source_items
    cast("AsyncMock", ctrl.get_dynamic_source_tracks).assert_not_awaited()


async def test_add_on_dynamic_queue_that_brings_nothing_new_keeps_the_queue() -> None:
    """An ADD whose tracks are all queued already records its source and leaves the items alone."""
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    tail = [_track(f"t{i}", artist=f"Tail{i}") for i in range(5)]
    _add_tail(ctrl, tail)
    before = list(ctrl._queue_data["q1"].items)
    album = _album("alb")
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: [tail[3]] if item is album else []
    )

    await ctrl._handle_play_media("q1", album, QueueOption.ADD)

    assert ctrl._queue_data["q1"].items == before
    assert album in ctrl._queue_data["q1"].source_items


async def test_add_dynamic_radio_onto_linear_queue_keeps_a_play_next_pick_in_front() -> None:
    """A linear queue that an ADD makes dynamic keeps its play-next pick in front of the new pool."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _linear_playing_queue(ctrl)
    _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(5)])
    wish = _track("wish", artist="Wish")
    # the radio offers the pick as well: the pool must not queue it a second time
    fresh = [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
    ctrl.get_dynamic_source_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[*fresh[:5], wish, *fresh[5:]]
    )

    await ctrl._handle_play_media("q1", wish, QueueOption.NEXT)
    await ctrl._handle_play_media("q1", _radio("dyn"), QueueOption.ADD)

    ids = _ids(ctrl)
    assert ctrl._queue_data["q1"].queue.is_dynamic
    assert ids[:2] == ["current", "wish"]
    assert ids.count("wish") == 1
    # the pool is sized against the kept current track and the pick
    assert len(ids) == 2 + MANAGED_POOL_TARGET - 1


async def test_play_next_picks_that_fill_the_pool_target_keep_a_new_mix_from_failing() -> None:
    """A linear queue whose play-next picks fill the pool target becomes dynamic without an error."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _linear_playing_queue(ctrl)
    album = _album("alb")
    album_tracks = [_track(f"a{i}", artist="AlbArtist") for i in range(MANAGED_POOL_TARGET + 5)]
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item, *_args, **_kwargs: (
            [ResolvedItem(track) for track in album_tracks]
            if item is album
            else [ResolvedItem(item)]
        )
    )
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: list(album_tracks) if item is album else []
    )
    ctrl.get_dynamic_source_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track(f"d{i}", artist=f"Artist{i}") for i in range(40)]
    )

    await ctrl._handle_play_media("q1", album, QueueOption.NEXT)
    await ctrl._handle_play_media("q1", _radio("dyn"), QueueOption.ADD)

    assert ctrl._queue_data["q1"].queue.is_dynamic
    assert _ids(ctrl) == ["current", *(track.item_id for track in album_tracks)]


async def test_add_on_dynamic_queue_keeps_the_order_of_same_artist_tracks() -> None:
    """What an ADD mixes in keeps its own order, also where adjacent tracks share an artist."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    _add_tail(ctrl, [_track(f"t{i}", artist=f"Tail{i}") for i in range(10)])
    playlist = _album("pl")
    playlist_tracks = [
        _track("p0", artist="Same"),
        _track("p1", artist="Same"),
        _track("p2", artist="Other"),
    ]
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: list(playlist_tracks) if item is playlist else []
    )

    await ctrl._handle_play_media("q1", playlist, QueueOption.ADD)

    assert [item_id for item_id in _ids(ctrl) if item_id.startswith("p")] == ["p0", "p1", "p2"]


async def test_transfer_keeps_the_play_next_picks() -> None:
    """A transferred queue keeps knowing which of its items were picked to play next."""
    ctrl = _controller(RecencySnapshot(now=NOW))
    _linear_playing_queue(ctrl)
    await ctrl._handle_play_media("q1", _track("wish", artist="Wish"), QueueOption.NEXT)
    picks = set(ctrl._queue_data["q1"].play_next_item_ids)
    target = PlayerQueue(
        queue_id="target", active=False, display_name="Target", available=True, items=0
    )
    ctrl._queue_data["target"] = PlayerQueueData(queue=target)
    ctrl._check_player_permission = Mock()  # type: ignore[method-assign]
    ctrl.mass.players.get_player = Mock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(
            type=PlayerType.PLAYER,
            active_group=None,
            synced_to=None,
            active_source=None,
            fake_paused=False,
        )
    )
    ctrl.stop = AsyncMock()  # type: ignore[method-assign]
    ctrl.load = AsyncMock()  # type: ignore[method-assign]
    ctrl.update_items = Mock()  # type: ignore[method-assign]
    ctrl._resolve_default_toggles = Mock()  # type: ignore[method-assign]

    await ctrl.transfer_queue("q1", "target", auto_play=False)

    assert picks
    # the player "target" holds the queue "q1" now
    assert ctrl.queue_id_for("target") == "q1"
    assert ctrl._queue_data["q1"].play_next_item_ids == picks
    assert ctrl._queue_data[ctrl.queue_id_for("q1")].play_next_item_ids == set()


async def test_play_next_mixed_batch_transition_plays_track_once() -> None:
    """NEXT of [track, dynamic radio] on a linear queue inserts the track next, exactly once."""
    random.seed(4)
    snapshot = RecencySnapshot(now=NOW)
    ctrl = _controller(snapshot)
    current = _track("current", artist="Cur")
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=1,
        state=PlaybackState.PLAYING,
        current_index=0,
        index_in_buffer=0,
        shuffle_enabled=False,
        is_dynamic=False,
    )
    ctrl._queue_data = {
        "q1": PlayerQueueData(queue=queue, items=[_queue_item("q1", current)], source_items=[])
    }
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    dynamic_candidates = [_track(f"d{i}", artist=f"Artist{i}") for i in range(10)]
    ctrl.get_dynamic_source_tracks = AsyncMock(return_value=dynamic_candidates)  # type: ignore[method-assign]
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: [item] if isinstance(item, Track) else []
    )
    wish = _track("wish", artist="Wish")

    await ctrl._handle_play_media("q1", [wish, _radio("dyn")], QueueOption.NEXT)

    ids = [
        item.media_item.item_id
        for item in ctrl._queue_data["q1"].items
        if item.media_item is not None
    ]
    # the radio feeds the new pool; the play-next track is inserted next, exactly once
    assert ids.count("wish") == 1, f"'wish' must appear exactly once: {ids}"
    assert ids[1] == "wish", f"expected 'wish' at index 1 (play next), got: {ids}"
    assert not any(item.item_id == "wish" for item in ctrl._queue_data["q1"].source_items), (
        "play-next track must not be recorded as a pool source"
    )
    assert ctrl._queue_data["q1"].queue.is_dynamic


async def test_play_next_mixed_container_transition_no_duplicates() -> None:
    """NEXT of [album, dynamic radio] on a linear queue pools the album without duplicating it."""
    random.seed(4)
    snapshot = RecencySnapshot(now=NOW)
    ctrl = _controller(snapshot)
    current = _track("current", artist="Cur")
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=1,
        state=PlaybackState.PLAYING,
        current_index=0,
        index_in_buffer=0,
        shuffle_enabled=False,
        is_dynamic=False,
    )
    ctrl._queue_data = {
        "q1": PlayerQueueData(queue=queue, items=[_queue_item("q1", current)], source_items=[])
    }
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    album = _album("alb")
    album_tracks = [_track(f"a{i}", artist=f"AlbArtist{i}") for i in range(5)]
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        return_value=[ResolvedItem(track) for track in album_tracks]
    )
    ctrl.get_dynamic_source_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track(f"d{i}", artist=f"Artist{i}") for i in range(10)]
    )
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: list(album_tracks) if item is album else []
    )

    await ctrl._handle_play_media("q1", [album, _radio("dyn")], QueueOption.NEXT)

    ids = [
        item.media_item.item_id
        for item in ctrl._queue_data["q1"].items
        if item.media_item is not None
    ]
    # the album feeds the new pool as a source; its expansion must not also be inserted
    assert any(item_id.startswith("a") for item_id in ids), f"album did not feed the pool: {ids}"
    assert len(ids) == len(set(ids)), f"duplicate items in queue: {ids}"


def _finite_radio(item_id: str) -> Radio:
    """Build a finite Radio (fixed tracklist, not dynamic, not endless) on the 'test' provider."""
    return Radio(
        item_id=item_id,
        provider="test",
        name=f"Show {item_id}",
        is_dynamic=False,
        is_endless=False,
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


async def test_finite_radio_that_resolves_to_nothing_is_not_a_source() -> None:
    """A show whose playlist is gone yields no items, so it must not become a source either."""
    ctrl = _controller(RecencySnapshot(now=NOW))
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=0,
        state=PlaybackState.IDLE,
        is_dynamic=False,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    show = _finite_radio("show")
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        side_effect=MediaNotFoundError("playlist not found in library: 14")
    )

    with pytest.raises(MusicAssistantError):
        await ctrl._handle_play_media("q1", show, QueueOption.REPLACE)

    # the AI Radio DJ arms off queue.sources, so a phantom source here would mean a
    # show "on air" on an empty queue
    assert show not in ctrl._queue_data["q1"].source_items
    assert queue.sources == []


async def test_play_finite_radio_records_source_and_enqueues_tracks() -> None:
    """Playing a finite radio resolves its tracklist and keeps it as a source, not a dynamic one."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=0,
        state=PlaybackState.IDLE,
        is_dynamic=False,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    show = _finite_radio("show")
    show_tracks = [_track(f"s{i}", artist=f"Artist{i}") for i in range(3)]
    ctrl._media_resolver._resolve_media_items = AsyncMock(  # type: ignore[method-assign]
        return_value=[ResolvedItem(track) for track in show_tracks]
    )

    await ctrl._handle_play_media("q1", show, QueueOption.REPLACE)

    queue_data = ctrl._queue_data["q1"]
    assert show in queue_data.source_items
    assert [source.item_id for source in queue.sources] == ["show"]
    assert not queue.is_dynamic
    ids = [item.media_item.item_id for item in queue_data.items if item.media_item is not None]
    assert ids == ["s0", "s1", "s2"]


async def test_add_finite_radio_on_dynamic_queue_feeds_pool() -> None:
    """ADD of a finite radio on a dynamic queue reaches the pool via its resolved tracklist."""
    random.seed(4)
    ctrl = _controller(RecencySnapshot(now=NOW))
    _dynamic_playing_queue(ctrl, [_track(f"d{i}", artist=f"Artist{i}") for i in range(40)])
    show = _finite_radio("show")
    show_tracks = [_track(f"s{i}", artist=f"ShowArtist{i}") for i in range(30)]
    ctrl.get_tracks_for_playback = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item: show_tracks if item is show else []
    )

    await ctrl._handle_play_media("q1", show, QueueOption.ADD)

    ctrl.get_tracks_for_playback.assert_any_await(show)
    ids = [
        item.media_item.item_id
        for item in ctrl._queue_data["q1"].items
        if item.media_item is not None
    ]
    assert any(item_id.startswith("s") for item_id in ids), f"show did not feed the pool: {ids}"
    assert show in ctrl._queue_data["q1"].source_items
