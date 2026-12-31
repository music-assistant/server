"""
End-to-end tests for the bounded managed radio pool through the real queue controller + DB.

Boots a hermetic MusicAssistant (fake `test` music provider + demo players) and exercises:
- a radio-flagged enqueue turning the whole queue into a small bounded pool (not the whole library);
- a refill drawing from the queue's dynamic sources, weighted per source (multiplicity) and
  hard-gated against the playlog recency windows.
"""

from __future__ import annotations

import asyncio
import logging
import time
from itertools import pairwise
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess, ProviderConfig
from music_assistant_models.enums import MediaType, ProviderFeature, ProviderType, QueueOption
from music_assistant_models.errors import MediaNotFoundError, ResourceTemporarilyUnavailable
from music_assistant_models.media_items import Album, Playlist, ProviderMapping, Track
from music_assistant_models.provider import ProviderManifest
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import CONF_PROVIDERS, DB_TABLE_MEDIA_PROGRESS
from music_assistant.controllers.player_queues import managed_pool
from music_assistant.controllers.player_queues.constants import (
    MANAGED_POOL_MAX,
    MANAGED_POOL_TARGET,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.helpers.provider_access import exact_provider
from music_assistant.mass import MusicAssistant
from music_assistant.models.metadata_provider import MetadataProvider
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.radio_playlist import radio_playlist_uri
from tests.common import set_music_source_access

from .conftest import demo_players, wait_for

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from music_assistant_models.media_items import ItemMapping, MediaItemType

HOUR = 3600
DAY = 24 * HOUR
TEST_USER = "e2e-user"


def _fail_fetches(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, failures: dict[int, Exception]
) -> Callable[[MediaItemType], Awaitable[list[Track]]]:
    """Make the given (1-based) calls of the queue's track fetch raise, the others run for real."""
    real_fetch = mass.player_queues.get_tracks_for_playback
    calls = 0

    async def _fetch(media_item: MediaItemType) -> list[Track]:
        nonlocal calls
        calls += 1
        if (err := failures.get(calls)) is not None:
            raise err
        return await real_fetch(media_item)

    monkeypatch.setattr(mass.player_queues, "get_tracks_for_playback", _fetch)
    return _fetch


async def _insert_play(mass: MusicAssistant, item_id: str, timestamp: int, userid: str) -> None:
    """Insert a fully-played track row into the playlog for the given user."""
    await mass.music.database.insert(
        DB_TABLE_MEDIA_PROGRESS,
        {
            "item_id": item_id,
            "provider": "test",
            "media_type": MediaType.TRACK.value,
            "name": f"Track {item_id}",
            "timestamp": timestamp,
            "fully_played": True,
            "seconds_played": 60,
            "userid": userid,
            "user_initiated": True,
        },
    )


async def _start_track_mix(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, similar_ids: list[str], heard: list[str]
) -> tuple[str, User]:
    """
    Start an Endless Mix from track 0_0_0 on a queue, without starting its audio.

    :param mass: The MusicAssistant instance.
    :param monkeypatch: The fixture that stubs the similar tracks and the start of the audio.
    :param similar_ids: The tracks the music service lists as similar to any track.
    :param heard: The tracks the listener heard a day ago.
    :return: The id of the queue and the listener.
    """
    test_prov = cast("MusicProvider", mass.get_provider("test"))
    user = await mass.webserver.auth.create_user("listener")
    set_current_user(user)
    for item_id in heard:
        await _insert_play(mass, item_id, int(time.time()) - DAY, user.user_id)
    similar = [await test_prov.get_track(item_id) for item_id in similar_ids]
    monkeypatch.setattr(test_prov, "get_similar_tracks", AsyncMock(return_value=similar))
    monkeypatch.setattr(mass.player_queues, "_start_queue", AsyncMock())
    queue = mass.player_queues.get_active_queue(demo_players(mass)[0].player_id)
    assert queue is not None
    seed = await test_prov.get_track("0_0_0")
    await mass.player_queues.play_media(
        queue.queue_id, radio_playlist_uri(seed), option=QueueOption.REPLACE
    )
    return queue.queue_id, user


def _queued_ids(mass: MusicAssistant, queue_id: str) -> list[str]:
    """Return the item ids of the tracks on a queue."""
    return [
        item.media_item.item_id for item in mass.player_queues.items(queue_id) if item.media_item
    ]


async def _play_through(mass: MusicAssistant, queue_id: str, user: User, songs: int) -> list[int]:
    """Play songs of a queue to their end, returning how many were upcoming after each refill."""
    queue = mass.player_queues.get(queue_id)
    assert queue is not None
    upcoming: list[int] = []
    for index in range(songs):
        item = mass.player_queues.items(queue_id)[index]
        assert item.media_item is not None
        queue.current_index, queue.current_item = index, item
        await mass.player_queues._fill_dynamic_tracks(queue_id)
        upcoming.append(len(mass.player_queues.items(queue_id)) - index - 1)
        if not upcoming[-1]:
            break
        await mass.music.mark_item_played(
            item.media_item, fully_played=True, userid=user.user_id, queue_id=queue_id
        )
    return upcoming


@pytest.mark.parametrize("heard", [[], ["1_0_0"], ["0_0_0"], ["0_0_0", "1_0_0"]])
@pytest.mark.asyncio
async def test_track_mix_with_one_similar_track_goes_on(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, heard: list[str]
) -> None:
    """A track mix with one similar track alternates the two songs, heard before or not."""
    songs = 30
    queue_id, user = await _start_track_mix(e2e_mass, monkeypatch, ["0_0_0", "1_0_0"], heard)

    upcoming = await _play_through(e2e_mass, queue_id, user, songs)

    # there is always one song to go on with, and never more
    assert upcoming == [1] * songs
    ids = _queued_ids(e2e_mass, queue_id)
    assert set(ids) == {"0_0_0", "1_0_0"}
    assert all(current != following for current, following in pairwise(ids))


@pytest.mark.asyncio
async def test_track_mix_leaves_heard_tracks_out_while_it_has_others(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track mix with enough unheard similar tracks queues none of the heard ones."""
    unheard = [f"1_0_{index}" for index in range(20)]
    heard = [f"2_0_{index}" for index in range(20)]

    queue_id, _user = await _start_track_mix(e2e_mass, monkeypatch, unheard + heard, heard)

    assert set(_queued_ids(e2e_mass, queue_id)) == {"0_0_0", *unheard}


@pytest.mark.asyncio
async def test_track_mix_without_similar_tracks_holds_the_seed(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track mix without any similar track queues its seed once."""
    queue_id, user = await _start_track_mix(e2e_mass, monkeypatch, [], [])

    assert await _play_through(e2e_mass, queue_id, user, 1) == [0]
    assert _queued_ids(e2e_mass, queue_id) == ["0_0_0"]


async def _add_similar_tracks_source(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, item_ids: list[str]
) -> AsyncMock:
    """Add a metadata provider that lists tracks of the music service, returning its lookup."""
    provider = MetadataProvider(
        mass,
        ProviderManifest(
            type=ProviderType.METADATA,
            domain="fake_similar",
            name="Fake similar tracks",
            description="Fake similar tracks",
            codeowners=["@music-assistant"],
        ),
        ProviderConfig(
            values={},
            type=ProviderType.METADATA,
            domain="fake_similar",
            instance_id="fake_similar",
            name="Fake similar tracks",
        ),
        {ProviderFeature.SIMILAR_TRACKS},
    )
    provider.available = True
    test_prov = cast("MusicProvider", mass.get_provider("test"))
    lookup = AsyncMock(return_value=[await test_prov.get_track(item_id) for item_id in item_ids])
    monkeypatch.setattr(provider, "get_similar_tracks", lookup)
    monkeypatch.setitem(mass._providers, "fake_similar", provider)
    return lookup


@pytest.mark.asyncio
async def test_track_mix_with_few_similar_tracks_is_topped_up(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mix with one similar track starts without the extra ones, and its refills add them."""
    extra_ids = [f"2_0_{index}" for index in range(10)]
    lookup = await _add_similar_tracks_source(e2e_mass, monkeypatch, extra_ids)
    extra_tracks, answer = lookup.return_value, asyncio.Event()

    async def _answer_later(*_args: object, **_kwargs: object) -> list[Track]:
        await answer.wait()
        return cast("list[Track]", extra_tracks)

    lookup.side_effect = _answer_later

    # the lookup has no answer yet, so a start or a refill that waits for it never returns
    async with asyncio.timeout(20):
        queue_id, user = await _start_track_mix(
            e2e_mass, monkeypatch, ["0_0_0", "1_0_0"], extra_ids[:5]
        )
        assert set(_queued_ids(e2e_mass, queue_id)) == {"0_0_0", "1_0_0"}
        await e2e_mass.player_queues._fill_dynamic_tracks(queue_id)
    assert set(_queued_ids(e2e_mass, queue_id)) == {"0_0_0", "1_0_0"}
    # the refill joined the lookup that was running
    assert lookup.await_count == 1
    (task_id,) = [task_id for task_id in e2e_mass._tracked_tasks if "top_up" in task_id]
    answer.set()
    await e2e_mass._tracked_tasks[task_id]

    upcoming = await _play_through(e2e_mass, queue_id, user, 30)

    ids = _queued_ids(e2e_mass, queue_id)
    assert min(upcoming) > 0
    assert set(ids) == {"0_0_0", "1_0_0", *extra_ids}
    # the extra tracks the listener heard before come after the ones that are new to them
    assert set(ids[2:7]) == set(extra_ids[5:])
    assert lookup.await_count == 1


@pytest.mark.parametrize("failure", [None, ResourceTemporarilyUnavailable("down")])
@pytest.mark.asyncio
async def test_track_mix_goes_on_without_a_top_up(
    e2e_mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception | None,
) -> None:
    """A mix whose extra lookup finds nothing or fails alternates its two songs, without a log."""
    lookup = await _add_similar_tracks_source(e2e_mass, monkeypatch, [])
    lookup.side_effect = failure
    caplog.set_level(logging.INFO)
    caplog.clear()
    queue_id, user = await _start_track_mix(e2e_mass, monkeypatch, ["0_0_0", "1_0_0"], [])

    assert await _play_through(e2e_mass, queue_id, user, 10) == [1] * 10

    assert set(_queued_ids(e2e_mass, queue_id)) == {"0_0_0", "1_0_0"}
    assert lookup.await_count >= 1
    if failure is None:
        assert lookup.await_count == 1
    assert "similar" not in caplog.text
    assert "top_up" not in caplog.text


@pytest.mark.asyncio
async def test_radio_enqueue_builds_bounded_pool(e2e_mass: MusicAssistant) -> None:
    """A radio-flagged enqueue turns the queue into a small bounded pool, not the whole library."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    seed = await test_prov.get_track("0_0_0")

    await e2e_mass.player_queues.play_media(
        queue_id, cast("MediaItemType | ItemMapping | str", seed), radio_mode=True
    )

    assert await wait_for(lambda: len(e2e_mass.player_queues.items(queue_id)) > 1), (
        "radio pool never populated"
    )
    items = e2e_mass.player_queues.items(queue_id)
    # bounded: a single-track radio yields ~target items, never the full 500-track library
    assert 1 < len(items) <= MANAGED_POOL_MAX
    queue = e2e_mass.player_queues.get(queue_id)
    assert queue is not None
    assert queue.sources  # the seed is kept as a dynamic source


@pytest.mark.asyncio
async def test_refill_gates_recent_and_weights_by_multiplicity(e2e_mass: MusicAssistant) -> None:
    """A managed-pool refill excludes recently-played tracks and favours the higher-multiplicity source."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    queue = e2e_mass.player_queues.get(queue_id)
    assert queue is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    # two albums (20 tracks each) as TRACKS sources; the second is added twice (multiplicity 2)
    album_single = await test_prov.get_album("0_0")  # tracks 0_0_0 .. 0_0_19
    album_double = await test_prov.get_album("1_0")  # tracks 1_0_0 .. 1_0_19
    sources = cast("list[MediaItemType]", [album_single, album_double, album_double])
    e2e_mass.player_queues.queue_data(queue_id).source_items = sources

    # singleton album: 5 tracks played a day ago -> within the 1-week song window -> offered last
    now = int(time.time())
    gated = [f"0_0_{i}" for i in range(5)]
    for item_id in gated:
        await _insert_play(e2e_mass, item_id, now - DAY, TEST_USER)
    # duplicated album: 5 tracks played 5h ago -> outside the 3h repeat-gap -> allowed
    for i in range(5):
        await _insert_play(e2e_mass, f"1_0_{i}", now - 5 * HOUR, TEST_USER)

    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=True)
    ids = [resolved.item.item_id for resolved in pool]

    assert 0 < len(pool) <= MANAGED_POOL_TARGET
    # the singleton's fresh tracks fill its share, so its within-window tracks wait
    assert not any(item_id in ids for item_id in gated)
    # per-base quota: the album added twice contributes more than the one added once
    single_count = sum(1 for tid in ids if tid.startswith("0_0_"))
    double_count = sum(1 for tid in ids if tid.startswith("1_0_"))
    assert double_count > single_count


@pytest.mark.asyncio
async def test_refill_dedupes_only_active_tail_not_played_history(e2e_mass: MusicAssistant) -> None:
    """A track in the played history can return on refill; only the current+unplayed tail is deduped."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    queue = e2e_mass.player_queues.get(queue_id)
    assert queue is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")  # tracks 0_0_0 .. 0_0_19
    sources = cast("list[MediaItemType]", [album])
    e2e_mass.player_queues.queue_data(queue_id).source_items = sources

    # simulate a queue with played history: 0_0_0..0_0_4 already played, 0_0_5 is the current track
    queue_items = [
        QueueItem.from_media_item(queue_id, await test_prov.get_track(f"0_0_{i}")) for i in range(6)
    ]
    e2e_mass.player_queues.queue_data(queue_id).items = queue_items
    queue.current_index = 5

    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)
    ids = [resolved.item.item_id for resolved in pool]

    # the active (current) track isn't duplicated into the upcoming pool
    assert "0_0_5" not in ids
    # but already-played history is not permanently excluded (no recency block in play here)
    assert any(f"0_0_{i}" in ids for i in range(5))


@pytest.mark.asyncio
async def test_finite_source_materializes_and_plays_through_once(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finite source is materialized once and dequeued progressively until it is exhausted."""
    # shrink the per-refill target so a single 20-track album is dequeued over several refills
    monkeypatch.setattr(managed_pool, "MANAGED_POOL_TARGET", 5)
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    queue = e2e_mass.player_queues.get(queue_id)
    assert queue is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")  # tracks 0_0_0 .. 0_0_19
    e2e_mass.player_queues.queue_data(queue_id).source_items = cast("list[MediaItemType]", [album])

    played: list[str] = []
    fills = 0
    # generous guard; a 20-track album drains in ~4 refills at the patched target of 5
    while e2e_mass.player_queues.queue_data(queue_id).source_items and fills < 20:
        pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=(fills == 0))
        played += [resolved.item.item_id for resolved in pool]
        fills += 1

    # progressive: it took several refills, not one dump of the whole album
    assert fills > 1
    # plays through once: every album track exactly once, never recycled as tracks age out
    assert sorted(played) == sorted(f"0_0_{i}" for i in range(20))
    # exhausted: the source is retired from the queue and its materialized state is released
    assert not e2e_mass.player_queues.queue_data(queue_id).source_items
    assert queue_id not in e2e_mass.player_queues._managed_pool._materialized


@pytest.mark.asyncio
async def test_recency_denied_track_rotates_to_back_not_dropped(e2e_mass: MusicAssistant) -> None:
    """A recency-denied finite-source track is kept for a fair second chance, not dropped."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    queue = e2e_mass.player_queues.get(queue_id)
    assert queue is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")  # tracks 0_0_0 .. 0_0_19
    uri = album.uri
    assert uri is not None
    e2e_mass.player_queues.queue_data(queue_id).source_items = cast("list[MediaItemType]", [album])

    # 5 tracks played an hour ago -> within the 3h duplicate gap -> recency-denied this round
    now = int(time.time())
    denied = [f"0_0_{i}" for i in range(5)]
    for item_id in denied:
        await _insert_play(e2e_mass, item_id, now - HOUR, TEST_USER)

    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=True)
    ids = [resolved.item.item_id for resolved in pool]

    # the denied tracks are not handed to the queue this round ...
    assert not any(item_id in ids for item_id in denied)
    mat = e2e_mass.player_queues._managed_pool._materialized[queue_id][uri]
    remaining = [track.item_id for track in mat.tracks]
    # ... but they are kept (rotated to the back of the deque), not dropped
    assert remaining[-len(denied) :] == denied
    # the 15 playable tracks were dispatched; the source is not yet exhausted
    assert mat.dispatched == {f"0_0_{i}" for i in range(5, 20)}
    assert e2e_mass.player_queues.queue_data(queue_id).source_items

    # once the recency block lifts, the held tracks get their second chance and the source exhausts
    await e2e_mass.music.database.delete(
        DB_TABLE_MEDIA_PROGRESS, {"provider": "test", "userid": TEST_USER}
    )
    pool2 = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)
    ids2 = sorted(resolved.item.item_id for resolved in pool2)

    assert ids2 == sorted(denied)
    assert not e2e_mass.player_queues.queue_data(queue_id).source_items


@pytest.mark.asyncio
async def test_source_heard_this_week_keeps_share_until_played_through(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finite source heard this week keeps its share and retires only once all of it played."""
    monkeypatch.setattr(managed_pool, "MANAGED_POOL_TARGET", 6)
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    # a dynamic radio playlist next to a finite album added once, as in a mixed queue
    seed = await test_prov.get_track("2_0_0")
    radio = await e2e_mass.music.get_item_by_uri(radio_playlist_uri(seed))
    assert isinstance(radio, Playlist)
    album = await test_prov.get_album("0_0")  # tracks 0_0_0 .. 0_0_19
    uri = album.uri
    assert uri is not None
    e2e_mass.player_queues.queue_data(queue_id).source_items = cast(
        "list[MediaItemType]", [radio, album]
    )

    # every album track was heard this week; 0_0_19 an hour ago, within the 3h duplicate gap
    now = int(time.time())
    for i in range(19):
        await _insert_play(e2e_mass, f"0_0_{i}", now - DAY - i * 5 * HOUR, TEST_USER)
    await _insert_play(e2e_mass, "0_0_19", now - HOUR, TEST_USER)
    oldest_first = [f"0_0_{i}" for i in range(18, -1, -1)]

    from_album: list[str] = []
    fills = 0
    while len(from_album) < len(oldest_first) and fills < 20:
        pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)
        batch = [
            resolved.item.item_id for resolved in pool if resolved.item.item_id.startswith("0_0_")
        ]
        # the album keeps its half of every refill, least recently played first
        assert len(batch) == min(3, len(oldest_first) - len(from_album))
        from_album += batch
        assert set(from_album) == set(oldest_first[: len(from_album)])
        fills += 1

    # the track within the gap is held back, and the album stays until it has played
    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)
    assert "0_0_19" not in [resolved.item.item_id for resolved in pool]
    mat = e2e_mass.player_queues._managed_pool._materialized[queue_id][uri]
    assert [track.item_id for track in mat.tracks] == ["0_0_19"]
    assert album in e2e_mass.player_queues.queue_data(queue_id).source_items

    # once it is out of the gap, the album plays it and retires
    await e2e_mass.music.database.delete(
        DB_TABLE_MEDIA_PROGRESS, {"provider": "test", "userid": TEST_USER, "item_id": "0_0_19"}
    )
    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)
    assert "0_0_19" in [resolved.item.item_id for resolved in pool]
    assert e2e_mass.player_queues.queue_data(queue_id).source_items == [radio]


@pytest.mark.asyncio
async def test_large_finite_source_is_paged_and_bounded(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source larger than the per-source cap is paged in as it drains, bounding internal state."""
    # a cap far below the album size forces paging: the deque must never hold the whole album
    monkeypatch.setattr(managed_pool, "MANAGED_POOL_SOURCE_CAP", 5)
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    queue = e2e_mass.player_queues.get(queue_id)
    assert queue is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")  # 20 tracks, well over the patched cap of 5
    uri = album.uri
    assert uri is not None
    e2e_mass.player_queues.queue_data(queue_id).source_items = cast("list[MediaItemType]", [album])

    played: list[str] = []
    max_held = 0
    fills = 0
    while e2e_mass.player_queues.queue_data(queue_id).source_items and fills < 20:
        pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)
        played += [resolved.item.item_id for resolved in pool]
        if mat := e2e_mass.player_queues._managed_pool._materialized.get(queue_id, {}).get(uri):
            max_held = max(max_held, len(mat.tracks))
        fills += 1

    # bounded: the materialized deque never held more than the per-source cap at once
    assert max_held <= 5
    # paged correctly: every track played exactly once despite being fetched in chunks
    assert sorted(played) == sorted(f"0_0_{i}" for i in range(20))
    assert not e2e_mass.player_queues.queue_data(queue_id).source_items


@pytest.mark.asyncio
async def test_dynamic_source_is_not_materialized(e2e_mass: MusicAssistant) -> None:
    """A dynamic-playlist source self-manages and is never materialized; only finite ones are."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    queue = e2e_mass.player_queues.get(queue_id)
    assert queue is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    # a dynamic radio playlist (self-managing) mixed with a finite album (materialized); the seed
    # sits mid-catalogue so its forward similar-track walk never reaches (and drains) the album
    seed = await test_prov.get_track("2_0_0")
    radio = await e2e_mass.music.get_item_by_uri(radio_playlist_uri(seed))
    assert isinstance(radio, Playlist)
    assert radio.is_dynamic
    album = await test_prov.get_album("0_0")
    e2e_mass.player_queues.queue_data(queue_id).source_items = cast(
        "list[MediaItemType]", [radio, album]
    )

    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)

    assert pool  # both sources feed the bounded pool
    materialized = e2e_mass.player_queues._managed_pool._materialized.get(queue_id, {})
    assert album.uri in materialized  # the finite source is materialized into a deque
    assert radio.uri not in materialized  # the dynamic playlist is left to self-manage


@pytest.mark.asyncio
async def test_failed_fetch_keeps_finite_source(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A finite source whose fetch fails stays in the mix and plays once a later fetch succeeds."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")  # tracks 0_0_0 .. 0_0_19
    sources = cast("list[MediaItemType]", [album])
    e2e_mass.player_queues.queue_data(queue_id).source_items = sources
    _fail_fetches(e2e_mass, monkeypatch, {1: ResourceTemporarilyUnavailable("throttled")})
    store_sources = MagicMock(wraps=e2e_mass.player_queues.store_sources)
    monkeypatch.setattr(e2e_mass.player_queues, "store_sources", store_sources)

    with caplog.at_level(logging.WARNING):
        pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=True)

    assert pool == []
    assert e2e_mass.player_queues.queue_data(queue_id).source_items == sources
    store_sources.assert_not_called()
    assert album.uri not in e2e_mass.player_queues._managed_pool._materialized.get(queue_id, {})
    assert any(
        record.levelno == logging.WARNING and album.name in record.getMessage()
        for record in caplog.records
    )

    # the next refill fetches the source again and brings its tracks in
    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)

    assert sorted(resolved.item.item_id for resolved in pool) == sorted(
        f"0_0_{i}" for i in range(20)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [[], MediaNotFoundError("playlist was deleted")],
    ids=["empty", "gone"],
)
async def test_finite_source_without_tracks_is_retired(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, outcome: list[Track] | Exception
) -> None:
    """A finite source that has no tracks, or no longer exists, leaves the mix."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")
    e2e_mass.player_queues.queue_data(queue_id).source_items = cast("list[MediaItemType]", [album])

    async def _fetch(_media_item: MediaItemType) -> list[Track]:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(e2e_mass.player_queues, "get_tracks_for_playback", _fetch)

    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=True)

    assert pool == []
    assert not e2e_mass.player_queues.queue_data(queue_id).source_items
    assert queue_id not in e2e_mass.player_queues._managed_pool._materialized


@pytest.mark.asyncio
async def test_failed_page_in_keeps_the_rest_of_a_large_source(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page-in that fails is retried on the next refill, so a large source still plays through."""
    monkeypatch.setattr(managed_pool, "MANAGED_POOL_SOURCE_CAP", 5)
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")  # 20 tracks, well over the patched cap of 5
    e2e_mass.player_queues.queue_data(queue_id).source_items = cast("list[MediaItemType]", [album])
    # the first fetch materializes the source, the second (its first page-in) fails
    _fail_fetches(e2e_mass, monkeypatch, {2: ResourceTemporarilyUnavailable("throttled")})

    played: list[str] = []
    fills = 0
    while e2e_mass.player_queues.queue_data(queue_id).source_items and fills < 20:
        pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)
        played += [resolved.item.item_id for resolved in pool]
        fills += 1

    assert sorted(played) == sorted(f"0_0_{i}" for i in range(20))
    assert not e2e_mass.player_queues.queue_data(queue_id).source_items


@pytest.mark.asyncio
async def test_not_found_while_its_service_is_not_loaded_keeps_source(
    e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A source reported not found while none of its services is loaded stays in the mix."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    e2e_mass.player_queues.queue_data(queue_id).userid = TEST_USER

    album = await test_prov.get_album("0_0")  # tracks 0_0_0 .. 0_0_19
    sources = cast("list[MediaItemType]", [album])
    e2e_mass.player_queues.queue_data(queue_id).source_items = sources
    # what the library raises for an item whose services are not loaded
    not_loaded = MediaNotFoundError(f"{album.name} is currently not available on any provider")
    _fail_fetches(e2e_mass, monkeypatch, {1: not_loaded})
    service_loaded = False
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.managed_pool.exact_provider",
        lambda mass, instance_id: exact_provider(mass, instance_id) if service_loaded else None,
    )
    store_sources = MagicMock(wraps=e2e_mass.player_queues.store_sources)
    monkeypatch.setattr(e2e_mass.player_queues, "store_sources", store_sources)

    with caplog.at_level(logging.WARNING):
        pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=True)

    assert pool == []
    assert e2e_mass.player_queues.queue_data(queue_id).source_items == sources
    store_sources.assert_not_called()
    assert any(
        record.levelno == logging.WARNING and album.name in record.getMessage()
        for record in caplog.records
    )

    # once its service is loaded again, the next refill brings the source's tracks in
    service_loaded = True
    pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=False)

    assert sorted(resolved.item.item_id for resolved in pool) == sorted(
        f"0_0_{i}" for i in range(20)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mappings", "kept"),
    [
        # their own account is not loaded; another user's account that holds it is
        ({"tidal--own": True, "test": False}, True),
        # their own account is loaded and does not find it
        ({"test": True}, False),
        # it is only on accounts this user may not use
        ({"test": False, "tidal--other": False}, False),
    ],
    ids=["own-account-not-loaded", "own-account-loaded", "no-own-account"],
)
async def test_not_found_for_a_limited_user_counts_only_their_services(
    e2e_mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mappings: dict[str, bool],
    kept: bool,
) -> None:
    """For a user limited to some music sources, only their own services can report a source gone."""
    queue_id = e2e_mass.player_queues.queue_id_for(demo_players(e2e_mass)[0].player_id)
    test_prov = cast("MusicProvider", e2e_mass.get_provider("test"))
    assert test_prov is not None
    user = User(user_id="limited", username="limited", role=UserRole.USER)
    e2e_mass.player_queues.queue_data(queue_id).userid = user.user_id
    # the "test" key stands for the loaded test provider, the others are accounts never loaded
    access = {
        test_prov.instance_id if key == "test" else key: ProviderAccess(
            owner=user.user_id if own else "someone-else"
        )
        for key, own in mappings.items()
    }
    set_music_source_access(
        e2e_mass, {key: value for key, value in access.items() if key != test_prov.instance_id}
    )
    e2e_mass.config.set(
        f"{CONF_PROVIDERS}/{test_prov.instance_id}/access", access[test_prov.instance_id].to_dict()
    )

    # a library album on exactly these accounts
    album = Album.from_dict((await test_prov.get_album("0_0")).to_dict())
    album.item_id = "1"
    album.provider = "library"
    album.provider_mappings = {
        ProviderMapping(
            item_id="0_0", provider_domain=instance.split("--")[0], provider_instance=instance
        )
        for instance in access
    }
    sources = cast("list[MediaItemType]", [album])
    e2e_mass.player_queues.queue_data(queue_id).source_items = sources
    _fail_fetches(e2e_mass, monkeypatch, {1: MediaNotFoundError(f"{album.name} was not found")})

    set_current_user(user)
    try:
        with caplog.at_level(logging.WARNING):
            pool = await e2e_mass.player_queues._managed_pool.fill(queue_id, is_initial=True)
    finally:
        set_current_user(None)

    assert pool == []
    assert (e2e_mass.player_queues.queue_data(queue_id).source_items == sources) is kept
    warned = any(
        record.levelno == logging.WARNING and album.name in record.getMessage()
        for record in caplog.records
    )
    assert warned is kept
