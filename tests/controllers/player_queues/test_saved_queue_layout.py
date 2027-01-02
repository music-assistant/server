"""
Tests for the layout a queue is saved in, against the rows installs hold.

The rows are literals (`saved_queue_rows`), not produced by the code under test. A key the writer
adds, renames or drops, or the reader stops reading, fails here: that is a change of stored user
data, and the rows of the releases before it must keep restoring.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, RepeatMode
from music_assistant_models.media_items import Album, Playlist, Radio, Track

from music_assistant.constants import ATTR_PLAY_ACTION_IN_PROGRESS
from music_assistant.controllers.player_queues.constants import CACHE_FORMAT_VERSION
from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bind_queue_id_for_registration, use_queue_id_binding
from tests.controllers.player_queues.saved_queue_rows import (
    ITEMS_2_9,
    ITEMS_2_10,
    ITEMS_2_11,
    ITEMS_CURRENT,
    STATE_2_9,
    STATE_2_10,
    STATE_2_10_1,
    STATE_2_11,
    STATE_CURRENT,
)

RADIO_PLAYLIST_URI = "radio_playlist://playlist/radio1"
ALBUM_URI = "library://album/a1"
TRACK_URI = "library://track/t1"


def test_the_saved_state_restores_every_field() -> None:
    """Each field of the saved state comes back as it was saved."""
    restored = _restore(STATE_CURRENT, ITEMS_CURRENT)

    queue = restored.queue
    assert (queue.queue_id, queue.display_name) == ("p1", "Player A")
    assert (queue.active, queue.available) == (True, True)
    assert queue.items == 2
    assert queue.shuffle_enabled is True
    assert queue.repeat_mode == RepeatMode.ALL
    assert queue.crossfade_enabled is True
    assert queue.autoplay_enabled is True
    assert (queue.overlay_enabled, queue.overlay_source, queue.overlay_volume) == (False, None, 100)
    assert queue.current_index == 1
    assert queue.ended is False
    assert queue.elapsed_time == 42.5
    assert queue.elapsed_time_last_updated == 1765000000.0
    assert queue.playback_speed == 1.0
    assert queue.state == PlaybackState.PAUSED
    assert queue.resume_pos == 40
    assert [source.uri for source in queue.sources] == [RADIO_PLAYLIST_URI]
    assert queue.is_dynamic is True
    assert queue.extra_attributes == {ATTR_PLAY_ACTION_IN_PROGRESS: False}
    assert [item.uri for item in restored.enqueued_media_items] == [RADIO_PLAYLIST_URI]
    assert len(restored.source_items) == 1
    assert isinstance(source_item := restored.source_items[0], Playlist)
    assert (source_item.uri, source_item.is_dynamic) == (RADIO_PLAYLIST_URI, True)
    assert restored.retired_source_items == []
    assert restored.credited_albums == {ALBUM_URI}
    assert restored.userid == "user-1"
    assert (restored.autoplay_override, restored.crossfade_override) == (False, True)
    assert restored.play_next_item_ids == {"item_1", "item_2"}
    assert restored.fade_ordered_until == "item_2"


def test_the_saved_items_restore_every_field() -> None:
    """Each field of the saved items comes back as it was saved, a track and a radio station."""
    restored = _restore(STATE_2_11, ITEMS_2_11)

    track_item, radio_item = restored.items
    assert (track_item.queue_id, track_item.queue_item_id) == ("p1", "item_1")
    assert (track_item.name, track_item.duration) == ("Artist A - Track A", 200)
    assert (track_item.sort_index, track_item.index, track_item.available) == (0, 0, True)
    assert track_item.userid == "user-1"
    assert track_item.extra_attributes == {"note": "kept"}
    assert track_item.image is not None
    assert track_item.image.path == "http://x/t1.jpg"
    assert track_item.origin is not None
    assert track_item.origin.container is not None
    assert track_item.origin.container.uri == ALBUM_URI
    assert (track_item.origin.provider_instance, track_item.origin.item_id) == ("test", "t1")
    track = track_item.media_item
    assert isinstance(track, Track)
    assert (track.uri, track.name, track.duration) == (TRACK_URI, "Track A", 200)
    assert [artist.uri for artist in track.artists] == ["library://artist/ar1"]
    assert track.album is not None
    assert track.album.uri == ALBUM_URI
    assert (track.disc_number, track.track_number) == (1, 3)
    assert [mapping.item_id for mapping in track.provider_mappings] == ["t1"]

    assert (radio_item.queue_item_id, radio_item.name) == ("item_2", "Station A")
    assert radio_item.duration is None
    assert (radio_item.sort_index, radio_item.index, radio_item.available) == (1, 1, True)
    assert (radio_item.origin, radio_item.userid) == (None, "user-1")
    assert isinstance(radio_item.media_item, Radio)
    assert radio_item.media_item.uri == "tunein://radio/r1"


def test_a_restored_queue_is_saved_in_the_same_layout() -> None:
    """Saving a restored queue writes the rows it was restored from."""
    restored = _restore(STATE_CURRENT, ITEMS_CURRENT)

    assert [item.added_by_autoplay for item in restored.items] == [False, True]
    _assert_same_layout(restored.to_cache(), STATE_CURRENT, "state")
    _assert_same_layout(restored.items_to_cache(), ITEMS_CURRENT, "items")


def test_the_play_next_picks_and_the_fade_order_come_back_after_a_save() -> None:
    """The play next picks and the end of the Smart Fades ordering survive a save and a restore."""
    queue_data = _restore(STATE_2_11, ITEMS_2_11)
    queue_data.play_next_item_ids = {"item_2", "item_1"}
    queue_data.fade_ordered_until = "item_1"

    restored = _restore(queue_data.to_cache(), queue_data.items_to_cache())

    assert restored.play_next_item_ids == {"item_1", "item_2"}
    assert restored.fade_ordered_until == "item_1"


def test_the_play_next_picks_are_saved_in_a_stable_order() -> None:
    """The play next picks are saved sorted, so an unchanged queue saves an identical row."""
    queue_data = _restore(STATE_CURRENT, ITEMS_2_11)
    queue_data.play_next_item_ids = {f"item_{index}" for index in range(10)}

    assert queue_data.to_cache()["play_next_item_ids"] == [f"item_{index}" for index in range(10)]


def test_a_queue_saved_by_the_2_11_betas_is_restored() -> None:
    """
    A queue saved by the 2.11 betas and release candidates restores as it was saved.

    They saved no play next picks, no end of the Smart Fades ordering, no Autoplay mark and no
    used-up sources, so it has none of them and its items count as the user's.
    """
    restored = _restore(STATE_2_11, ITEMS_2_11)

    assert (restored.play_next_item_ids, restored.fade_ordered_until) == (set(), None)
    assert restored.retired_source_items == []
    assert [item.added_by_autoplay for item in restored.items] == [False, False]
    _assert_same_layout(
        restored.to_cache(),
        {
            **STATE_2_11,
            "retired_source_items": [],
            "fade_ordered_until": None,
            "play_next_item_ids": [],
        },
        "state",
    )
    _assert_same_layout(
        restored.items_to_cache(),
        [{**item, "added_by_autoplay": False} for item in ITEMS_2_11],
        "items",
    )


@pytest.mark.parametrize(
    ("saved_state", "overrides"),
    [
        pytest.param(STATE_2_10, (None, True), id="2.10.2 to 2.10.15"),
        pytest.param(STATE_2_10_1, (None, None), id="2.10.1 without the pinned overrides"),
    ],
)
def test_a_queue_saved_by_2_10_is_restored(
    saved_state: dict[str, Any], overrides: tuple[bool | None, bool | None]
) -> None:
    """
    A queue saved by 2.10 restores with its settings, sources and items.

    Its items carry no user yet, so they play for the queue's owner, and the play action that
    was in progress when it was saved is over.
    """
    restored = _restore(saved_state, ITEMS_2_10)

    queue = restored.queue
    assert (queue.queue_id, queue.items, queue.current_index) == ("p1", 1, 0)
    assert (queue.shuffle_enabled, queue.repeat_mode) == (True, RepeatMode.ALL)
    assert (queue.crossfade_enabled, queue.autoplay_enabled) == (True, True)
    assert (queue.elapsed_time, queue.state, queue.resume_pos) == (42.5, PlaybackState.PAUSED, 40)
    assert [source.uri for source in queue.sources] == [RADIO_PLAYLIST_URI]
    assert queue.is_dynamic is True
    assert queue.extra_attributes == {ATTR_PLAY_ACTION_IN_PROGRESS: False}
    assert [item.uri for item in restored.enqueued_media_items] == [RADIO_PLAYLIST_URI]
    assert [item.uri for item in restored.source_items] == [RADIO_PLAYLIST_URI]
    assert restored.credited_albums == {ALBUM_URI}
    assert restored.userid == "user-1"
    assert (restored.autoplay_override, restored.crossfade_override) == overrides
    (item,) = restored.items
    assert (item.queue_item_id, item.sort_index, item.userid, item.origin) == (
        "item_1",
        0,
        "user-1",
        None,
    )
    assert isinstance(item.media_item, Track)
    assert item.media_item.uri == TRACK_URI
    assert item.media_item.album is not None
    assert item.media_item.album.uri == ALBUM_URI


def test_a_queue_saved_by_2_9_is_restored() -> None:
    """
    A queue saved by 2.9, before the envelope, restores with its settings and items.

    Its autoplay setting comes from the key 2.9 saved it under. It pinned no overrides and
    credited no album, and its items play for the queue's owner.
    """
    restored = _restore(STATE_2_9, ITEMS_2_9)

    queue = restored.queue
    assert (queue.queue_id, queue.display_name, queue.items) == ("p1", "Player A", 1)
    assert (queue.shuffle_enabled, queue.repeat_mode) == (True, RepeatMode.ALL)
    assert (queue.autoplay_enabled, queue.crossfade_enabled) == (True, False)
    assert (queue.current_index, queue.elapsed_time, queue.resume_pos) == (0, 42.5, 40)
    assert queue.state == PlaybackState.PAUSED
    assert (queue.sources, queue.is_dynamic) == ([], False)
    assert queue.extra_attributes == {ATTR_PLAY_ACTION_IN_PROGRESS: False}
    assert len(restored.enqueued_media_items) == 1
    assert isinstance(enqueued := restored.enqueued_media_items[0], Album)
    assert enqueued.uri == ALBUM_URI
    assert restored.source_items == []
    assert restored.credited_albums == set()
    assert restored.userid == "user-1"
    assert (restored.autoplay_override, restored.crossfade_override) == (None, None)
    (item,) = restored.items
    assert (item.queue_item_id, item.name, item.duration) == ("item_1", "Artist A - Track A", 200)
    assert (item.userid, item.origin) == ("user-1", None)
    assert item.media_type == MediaType.TRACK
    assert isinstance(item.media_item, Track)
    assert [artist.uri for artist in item.media_item.artists] == ["library://artist/ar1"]


@pytest.mark.parametrize(
    "saved_state",
    [
        pytest.param(
            {**STATE_2_11, "cache_format_version": CACHE_FORMAT_VERSION + 1},
            id="incompatible format version",
        ),
        pytest.param(
            {"cache_format_version": CACHE_FORMAT_VERSION, "queue": {"queue_id": "p1"}},
            id="queue without its required fields",
        ),
    ],
)
async def test_a_saved_state_that_cannot_be_read_gives_a_fresh_queue(
    saved_state: dict[str, Any],
) -> None:
    """A saved state the reader cannot use is discarded: the player gets a fresh, empty queue."""
    queues = MagicMock()
    use_queue_id_binding(queues)
    queues._queue_data = {}
    queues.mass.cache.get = AsyncMock(side_effect=[saved_state, copy.deepcopy(ITEMS_2_11)])
    player: Any = SimpleNamespace(player_id="p1", name="Player A", available=True)
    queues.mass.players.get_player = MagicMock(return_value=player)
    queue_id = bind_queue_id_for_registration(queues, "p1")

    await PlayerQueuesController.on_player_register(queues, player)

    queue_data = queues._queue_data[queue_id]
    assert (queue_data.queue.items, queue_data.items) == (0, [])
    assert queue_data.queue.shuffle_enabled is False
    assert queue_data.enqueued_media_items == []
    queues.logger.warning.assert_called_once()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        pytest.param("credited_albums", None, id="credited albums"),
        pytest.param("enqueued_media_items", None, id="enqueued media"),
        pytest.param("source_items", [{"not": "a media item"}], id="source items"),
        pytest.param("retired_source_items", [{"not": "a media item"}], id="used-up sources"),
    ],
)
def test_a_half_written_value_keeps_the_rest_of_the_queue(key: str, value: Any) -> None:
    """A missing or unreadable server value is left empty; the settings and items come back."""
    restored = _restore({**STATE_2_11, key: value}, ITEMS_2_11)

    assert getattr(restored, key) in ([], set())
    assert (restored.queue.shuffle_enabled, restored.queue.current_index) == (True, 1)
    assert [item.queue_item_id for item in restored.items] == ["item_1", "item_2"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        pytest.param("play_next_item_ids", None, id="picks none"),
        pytest.param("play_next_item_ids", "item_1", id="picks a string"),
        pytest.param("play_next_item_ids", ["item_1", 2], id="picks with a number"),
        pytest.param("fade_ordered_until", 2, id="fade order a number"),
        pytest.param("fade_ordered_until", ["item_2"], id="fade order a list"),
    ],
)
def test_a_half_written_pick_or_fade_order_keeps_the_rest_of_the_queue(
    key: str, value: Any
) -> None:
    """An unreadable play next pick or fade order is left empty; the rest of the queue comes back."""
    restored = _restore({**STATE_CURRENT, key: value}, ITEMS_2_11)

    assert getattr(restored, key) in (set(), None)
    assert restored.credited_albums == {ALBUM_URI}
    assert (restored.queue.shuffle_enabled, restored.queue.current_index) == (True, 1)
    assert [item.queue_item_id for item in restored.items] == ["item_1", "item_2"]


def _restore(state: dict[str, Any], items: list[dict[str, Any]]) -> PlayerQueueData:
    """Restore a queue from copies of the given saved rows."""
    return PlayerQueueData.from_cache(copy.deepcopy(state), copy.deepcopy(items))


def _assert_same_layout(written: Any, saved: Any, path: str) -> None:
    """
    Assert that a written row has the keys and the values of the saved one.

    Inside a media item only a key that went missing fails: the models package owns its fields
    and adds some now and then, and the tests above check what is read from it.

    :param written: The row as the code writes it now.
    :param saved: The saved row it must match.
    :param path: Where in the row the comparison is, for the failure message.
    """
    if isinstance(saved, dict) and "media_type" in saved:
        _assert_keys_kept(written, saved, path)
    elif isinstance(saved, dict):
        assert isinstance(written, dict), path
        assert written.keys() == saved.keys(), f"{path}: {sorted(written.keys() ^ saved.keys())}"
        for key, value in saved.items():
            _assert_same_layout(written[key], value, f"{path}.{key}")
    elif isinstance(saved, list):
        assert isinstance(written, list), path
        assert len(written) == len(saved), path
        for index, (written_value, saved_value) in enumerate(zip(written, saved, strict=True)):
            _assert_same_layout(written_value, saved_value, f"{path}[{index}]")
    else:
        assert written == saved, path


def _assert_keys_kept(written: Any, saved: Any, path: str) -> None:
    """Assert that every key of a saved media item, also the nested ones, is still written."""
    if isinstance(saved, dict):
        assert isinstance(written, dict), path
        missing = saved.keys() - written.keys()
        assert not missing, f"{path}: {sorted(missing)}"
        for key, value in saved.items():
            _assert_keys_kept(written[key], value, f"{path}.{key}")
    elif isinstance(saved, list):
        assert isinstance(written, list), path
        assert len(written) == len(saved), path
        for index, (written_value, saved_value) in enumerate(zip(written, saved, strict=True)):
            _assert_keys_kept(written_value, saved_value, f"{path}[{index}]")
