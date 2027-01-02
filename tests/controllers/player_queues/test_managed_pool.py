"""Tests for the managed-pool refill allocator (player_queues/managed_pool.py)."""

from __future__ import annotations

import random
from collections import Counter, deque
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import (
    Album,
    Artist,
    Genre,
    ItemMapping,
    MediaItem,
    Playlist,
    ProviderMapping,
    Radio,
    Track,
)
from music_assistant_models.queue_item import QueueItemOrigin
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.music.recency import RecencySnapshot, RecencyWindows, song_keys
from music_assistant.controllers.player_queues.managed_pool import (
    DynamicFillMode,
    DynamicSource,
    ManagedPool,
    PoolWeightModel,
    _MaterializedSource,
    allocate_refill,
    gate_tracks,
)
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType

NOW = 1_000_000_000
HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * 24 * HOUR
GAP = 3 * HOUR


def _track(item_id: str) -> Track:
    """Build a Track on the 'test' provider with a single artist and provider mapping."""
    return Track(
        item_id=item_id,
        provider="test",
        name=f"Track {item_id}",
        duration=60,
        artists=UniqueList(
            [ItemMapping(item_id="a", provider="test", name="A", media_type=MediaType.ARTIST)]
        ),
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _artist_track(item_id: str, artist: str) -> Track:
    """Build a Track on the 'test' provider with the given single named artist."""
    return Track(
        item_id=item_id,
        provider="test",
        name=f"Track {item_id}",
        duration=60,
        artists=UniqueList(
            [
                ItemMapping(
                    item_id=artist.lower(),
                    provider="test",
                    name=artist,
                    media_type=MediaType.ARTIST,
                )
            ]
        ),
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _version_track(item_id: str, name: str, artist: str) -> Track:
    """Build a Track with an explicit title and single named artist."""
    return Track(
        item_id=item_id,
        provider="test",
        name=name,
        duration=60,
        artists=UniqueList(
            [
                ItemMapping(
                    item_id=artist.lower(),
                    provider="test",
                    name=artist,
                    media_type=MediaType.ARTIST,
                )
            ]
        ),
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
    )


def _source(
    candidate_ids: list[str],
    *,
    multiplicity: int = 1,
    fill_mode: DynamicFillMode = DynamicFillMode.TRACKS,
) -> DynamicSource:
    """Build a DynamicSource with the given candidate track ids."""
    return DynamicSource(
        media_item=_track("seed"),
        multiplicity=multiplicity,
        fill_mode=fill_mode,
        candidates=[_track(cid) for cid in candidate_ids],
    )


def _artist_source(
    pairs: list[tuple[str, str]],
    *,
    multiplicity: int = 1,
    fill_mode: DynamicFillMode = DynamicFillMode.TRACKS,
) -> DynamicSource:
    """Build a DynamicSource from (track_id, artist) pairs."""
    return DynamicSource(
        media_item=_track("seed"),
        multiplicity=multiplicity,
        fill_mode=fill_mode,
        candidates=[_artist_track(item_id, artist) for item_id, artist in pairs],
    )


def _snapshot(
    played: dict[str, int] | None = None, *, artists_played: dict[str, int] | None = None
) -> RecencySnapshot:
    """Build a snapshot marking the given track ids (and artist names) as played."""
    return RecencySnapshot(
        now=NOW,
        song_ts={("test", item_id): ts for item_id, ts in (played or {}).items()},
        artist_ts={name.lower(): ts for name, ts in (artists_played or {}).items()},
    )


def _tracks(items: list[Track] | list[ResolvedItem]) -> list[Track]:
    """Return the given tracks, or the tracks of the given pool picks."""
    return [cast("Track", item.item) if isinstance(item, ResolvedItem) else item for item in items]


def _artists(items: list[Track] | list[ResolvedItem]) -> list[str]:
    return [track.artists[0].name for track in _tracks(items)]


def _ids(items: list[Track] | list[ResolvedItem]) -> list[str]:
    return [track.item_id for track in _tracks(items)]


def test_empty_slots_returns_empty() -> None:
    """Asking for zero (or fewer) slots returns nothing."""
    source = _source(["a", "b"])
    assert (
        allocate_refill(
            [source], slots=0, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
        )
        == []
    )


def test_no_sources_returns_empty() -> None:
    """No sources returns nothing."""
    assert (
        allocate_refill(
            [], slots=5, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
        )
        == []
    )


def test_per_base_quota_equal_share() -> None:
    """Two equally-weighted sources split the slots evenly, regardless of catalogue size."""
    sources = [
        _source([f"a{i}" for i in range(20)]),
        _source([f"b{i}" for i in range(20)]),
    ]
    result = allocate_refill(
        sources, slots=10, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )
    counts = Counter("a" if tid.startswith("a") else "b" for tid in _ids(result))
    assert counts["a"] == 5
    assert counts["b"] == 5


def test_multiplicity_increases_share() -> None:
    """A source added 3x gets ~3x the slots of one added once (per-base quota)."""
    sources = [
        _source([f"a{i}" for i in range(20)], multiplicity=1),
        _source([f"b{i}" for i in range(20)], multiplicity=3),
    ]
    result = allocate_refill(
        sources, slots=8, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )
    counts = Counter("a" if tid.startswith("a") else "b" for tid in _ids(result))
    assert counts["b"] == 6
    assert counts["a"] == 2


def test_weighted_sources_are_spread_across_batch() -> None:
    """A higher-weight source is mixed through the batch instead of emitted as one block."""
    sources = [
        _source([f"a{i}" for i in range(20)]),
        _source([f"b{i}" for i in range(20)], multiplicity=2),
        _source([f"c{i}" for i in range(20)]),
        _source([f"d{i}" for i in range(20)]),
    ]
    result = allocate_refill(
        sources, slots=25, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )
    b_positions = [index for index, item_id in enumerate(_ids(result)) if item_id[0] == "b"]
    # each source's tracks are spread evenly over the batch, so b's 10 tracks (of 25) start
    # within the first 4 and end within the last 4, whatever the random draw
    assert len(result) == 25
    assert len(b_positions) == 10
    assert b_positions[0] <= 3
    assert b_positions[-1] >= 21


def test_size_multiplicity_weights_by_catalogue_size() -> None:
    """Under SIZE_MULTIPLICITY, the larger-catalogue source dominates the pool."""
    sources = [
        _source(["a0", "a1"], multiplicity=1),
        _source([f"b{i}" for i in range(20)], multiplicity=1),
    ]
    result = allocate_refill(
        sources,
        slots=11,
        pool_keys=set(),
        snapshot=_snapshot(),
        windows=RecencyWindows(),
        weight_model=PoolWeightModel.SIZE_MULTIPLICITY,
    )
    counts = Counter("a" if tid.startswith("a") else "b" for tid in _ids(result))
    # weights 2 vs 20 split the 11 slots 1:10; an equal weight per source would give a both
    # of its tracks
    assert counts == {"a": 1, "b": 10}


def test_repeat_gap_hard_exclusion() -> None:
    """A duplicated source's candidate played within the repeat-gap is excluded entirely."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    sources = [_source(["hot", "cold"], multiplicity=2)]
    snapshot = _snapshot({"hot": NOW - HOUR, "cold": NOW - 10 * HOUR})
    result = allocate_refill(sources, slots=10, pool_keys=set(), snapshot=snapshot, windows=windows)
    assert "hot" not in _ids(result)
    assert "cold" in _ids(result)


def test_singleton_window_vs_duplicate_gap() -> None:
    """A 5h-old track waits behind fresh ones as a singleton, not as a duplicate (3h gap)."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    singleton = _source(["s", "s_fresh"], multiplicity=1)
    duplicate = _source(["d", "d_fresh"], multiplicity=2)
    snapshot = _snapshot({"s": NOW - 5 * HOUR, "d": NOW - 5 * HOUR})
    result = allocate_refill(
        [singleton, duplicate], slots=3, pool_keys=set(), snapshot=snapshot, windows=windows
    )
    assert "s" not in _ids(result)
    assert "d" in _ids(result)


def test_singleton_keeps_share_with_tracks_heard_this_week() -> None:
    """A singleton whose tracks were all heard this week keeps its share, oldest play first."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    playlist = _source(["p1", "p2", "p3", "p4"])
    mix = _source([f"m{i}" for i in range(20)], fill_mode=DynamicFillMode.DYNAMIC)
    snapshot = _snapshot(
        {"p1": NOW - 2 * DAY, "p2": NOW - 6 * DAY, "p3": NOW - DAY, "p4": NOW - 4 * DAY}
    )
    result = allocate_refill(
        [playlist, mix], slots=4, pool_keys=set(), snapshot=snapshot, windows=windows
    )
    assert [tid for tid in _ids(result) if tid.startswith("p")] == ["p2", "p4"]


def test_singleton_never_offers_track_within_duplicate_gap() -> None:
    """A singleton's track played within the duplicate gap is held back, even with room to spare."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    playlist = _source(["hot", "warm"])
    mix = _source([f"m{i}" for i in range(20)], fill_mode=DynamicFillMode.DYNAMIC)
    snapshot = _snapshot({"hot": NOW - HOUR, "warm": NOW - 2 * DAY})
    result = allocate_refill(
        [playlist, mix], slots=10, pool_keys=set(), snapshot=snapshot, windows=windows
    )
    assert "warm" in _ids(result)
    assert "hot" not in _ids(result)


def test_duplicated_source_keeps_its_order_on_the_gap() -> None:
    """A source added twice offers tracks heard this week in its own order, never within the gap."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    source = _source(["recent", "hot", "old"], multiplicity=2)
    snapshot = _snapshot({"recent": NOW - DAY, "hot": NOW - HOUR, "old": NOW - 6 * DAY})
    result = allocate_refill(
        [source], slots=10, pool_keys=set(), snapshot=snapshot, windows=windows
    )
    assert _ids(result) == ["recent", "old"]


def test_singleton_with_fresh_tracks_left_offers_those_first() -> None:
    """A singleton with fresh tracks left fills its share from them, in its own order."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    heard = [f"h{i}" for i in range(5)]
    playlist = _source(heard + [f"f{i}" for i in range(20)])
    mix = _source([f"m{i}" for i in range(20)], fill_mode=DynamicFillMode.DYNAMIC)
    snapshot = _snapshot(dict.fromkeys(heard, NOW - 2 * DAY))
    result = allocate_refill(
        [playlist, mix], slots=10, pool_keys=set(), snapshot=snapshot, windows=windows
    )
    assert [tid for tid in _ids(result) if not tid.startswith("m")] == [f"f{i}" for i in range(5)]


def test_least_recently_played_first() -> None:
    """A dynamic batch is ordered never-played first, then oldest play before most recent."""
    windows = RecencyWindows(song_seconds=0)  # gate off so we only test ordering
    source = _source(["recent", "old", "never"], fill_mode=DynamicFillMode.DYNAMIC)
    snapshot = _snapshot({"recent": NOW - 10, "old": NOW - 100_000})
    result = allocate_refill([source], slots=3, pool_keys=set(), snapshot=snapshot, windows=windows)
    assert _ids(result) == ["never", "old", "recent"]


def test_tracks_mode_preserves_candidate_order() -> None:
    """A finite (TRACKS) source keeps its materialized order instead of re-sorting by recency."""
    windows = RecencyWindows(song_seconds=0)  # gate off so we only test ordering
    source = _source(["recent", "old", "never"], fill_mode=DynamicFillMode.TRACKS)
    snapshot = _snapshot({"recent": NOW - 10, "old": NOW - 100_000})
    result = allocate_refill([source], slots=3, pool_keys=set(), snapshot=snapshot, windows=windows)
    assert _ids(result) == ["recent", "old", "never"]


def test_pool_keys_excluded() -> None:
    """A candidate already in the pool is never re-added."""
    source = _source(["a", "b", "c"])
    in_pool = _track("b")
    result = allocate_refill(
        [source], slots=10, pool_keys={in_pool}, snapshot=_snapshot(), windows=RecencyWindows()
    )
    assert "b" not in _ids(result)
    assert set(_ids(result)) == {"a", "c"}


def test_pool_song_keys_exclude_other_version() -> None:
    """A different catalog version of an already-queued song is skipped too."""
    queued = _version_track("amber-1", "Amber", "The Thrillseekers")
    other_version = _version_track("amber-2", "Amber", "The Thrillseekers")
    fresh = _version_track("other", "Two Bodies", "Flight Facilities")
    source = DynamicSource(
        media_item=_track("seed"),
        multiplicity=1,
        fill_mode=DynamicFillMode.TRACKS,
        candidates=[other_version, fresh],
    )
    result = allocate_refill(
        [source],
        slots=10,
        pool_keys={queued},
        pool_song_keys=song_keys(queued),
        snapshot=_snapshot(),
        windows=RecencyWindows(),
    )
    assert _ids(result) == ["other"]


def test_batch_never_contains_two_versions_of_same_song() -> None:
    """Two catalog versions of the same song offered in one refill yield only one pick."""
    sources = [
        DynamicSource(
            media_item=_track("seed"),
            multiplicity=1,
            fill_mode=DynamicFillMode.DYNAMIC,
            candidates=[
                _version_track("amber-1", "Amber", "The Thrillseekers"),
                _version_track("amber-2", "Amber (Remastered 2019)", "The Thrillseekers"),
                _version_track("other", "Two Bodies", "Flight Facilities"),
            ],
        )
    ]
    result = allocate_refill(
        sources, slots=10, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )
    assert len([tid for tid in _ids(result) if tid.startswith("amber")]) == 1
    assert "other" in _ids(result)


def test_never_exceeds_slots() -> None:
    """The result never contains more than the requested number of slots."""
    source = _source([f"a{i}" for i in range(50)])
    result = allocate_refill(
        [source], slots=7, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )
    assert len(result) == 7


def test_no_duplicates_across_sources() -> None:
    """A track offered by two sources is added only once."""
    shared = [f"x{i}" for i in range(10)]
    sources = [_source(shared), _source(shared)]
    result = allocate_refill(
        sources, slots=10, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )
    assert len(_ids(result)) == len(set(_ids(result)))


def test_all_gated_falls_back_ungated() -> None:
    """When every candidate is within the window, the ungated least-recently-played set is used."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    source = _source(["a", "b", "c"])
    snapshot = _snapshot({"a": NOW - HOUR, "b": NOW - 2 * HOUR, "c": NOW - 3 * HOUR})
    result = allocate_refill([source], slots=2, pool_keys=set(), snapshot=snapshot, windows=windows)
    # all are recent, but playback must not stall: the two least-recently-played come back
    assert _ids(result) == ["c", "b"]


def _container[T: MediaItem](media_class: type[T], **kwargs: Any) -> T:
    """Build a container of the given class on the 'test' provider, named after its class."""
    item_id = media_class.__name__.lower()
    return media_class(
        item_id=item_id,
        provider="test",
        name=media_class.__name__,
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
        },
        **kwargs,
    )


def _container_uri(pick: ResolvedItem) -> str | None:
    """Return the uri of the container a pool pick has as its origin, if any."""
    return pick.origin.container.uri if pick.origin and pick.origin.container else None


def _from(container: MediaItemType, candidate_ids: list[str]) -> DynamicSource:
    """Build a DynamicSource for the given container with the given candidate track ids."""
    return DynamicSource(
        media_item=container,
        multiplicity=1,
        fill_mode=DynamicFillMode.TRACKS,
        candidates=[_track(cid) for cid in candidate_ids],
    )


@pytest.mark.parametrize(
    ("container", "pinned"),
    [
        pytest.param(_container(Playlist), True, id="playlist"),
        pytest.param(_container(Album), True, id="album"),
        pytest.param(_container(Radio, is_dynamic=True), True, id="dynamic radio"),
        pytest.param(_container(Artist), False, id="artist"),
        pytest.param(_container(Genre), False, id="genre"),
        pytest.param(_container(Radio, is_dynamic=False, is_endless=False), False, id="show"),
    ],
)
def test_each_pick_comes_from_its_source(container: MediaItemType, pinned: bool) -> None:
    """A pick has the source it was picked from as its origin, pinned as when played on its own."""
    result = allocate_refill(
        [_from(container, ["a", "b"])],
        slots=2,
        pool_keys=set(),
        snapshot=_snapshot(),
        windows=RecencyWindows(),
    )

    expected_ids = _ids(result) if pinned else [None, None]
    assert [pick.origin for pick in result] == [
        QueueItemOrigin(
            container=ItemMapping.from_item(container),
            provider_instance="test" if item_id else None,
            item_id=item_id,
        )
        for item_id in expected_ids
    ]


def test_picks_of_a_mix_come_from_their_own_source() -> None:
    """Each pick of a mix has the source it was picked from as its origin."""
    playlist = _container(Playlist)
    station = _container(Radio, is_dynamic=True)
    sources = [_from(playlist, ["p0", "p1"]), _from(station, ["r0", "r1"])]

    result = allocate_refill(
        sources, slots=4, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )

    origins = {pick.item.item_id: _container_uri(pick) for pick in result}
    assert origins == {
        "p0": playlist.uri,
        "p1": playlist.uri,
        "r0": station.uri,
        "r1": station.uri,
    }


def test_a_track_source_gives_its_track_no_origin() -> None:
    """A track added to the mix is no container, so it has no origin, as when played on its own."""
    result = allocate_refill(
        [_source(["a"])], slots=1, pool_keys=set(), snapshot=_snapshot(), windows=RecencyWindows()
    )

    assert [pick.origin for pick in result] == [None]


def test_an_ungated_fallback_pick_comes_from_its_source() -> None:
    """A pick of the ungated fallback has the source it was picked from as its origin."""
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    playlist = _container(Playlist)
    snapshot = _snapshot({"a": NOW - HOUR, "b": NOW - 2 * HOUR})

    result = allocate_refill(
        [_from(playlist, ["a", "b"])], slots=2, pool_keys=set(), snapshot=snapshot, windows=windows
    )

    assert _ids(result) == ["b", "a"]
    assert [_container_uri(pick) for pick in result] == [playlist.uri] * 2


def test_randomized_order_is_reproducible_under_seed() -> None:
    """A fixed seed reproduces the interleave while a different seed varies it."""
    sources = [
        _source([f"a{i}" for i in range(10)], multiplicity=2),
        _source([f"b{i}" for i in range(10)]),
    ]
    snapshot = _snapshot({"a3": NOW - 10, "b1": NOW - 20})
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)
    random.seed(123)
    first = _ids(
        allocate_refill(sources, slots=6, pool_keys=set(), snapshot=snapshot, windows=windows)
    )
    random.seed(123)
    second = _ids(
        allocate_refill(sources, slots=6, pool_keys=set(), snapshot=snapshot, windows=windows)
    )
    random.seed(124)
    third = _ids(
        allocate_refill(sources, slots=6, pool_keys=set(), snapshot=snapshot, windows=windows)
    )
    assert first == second
    assert first != third


def test_gate_tracks_drops_recent() -> None:
    """gate_tracks drops tracks played within the song window, keeping order."""
    windows = RecencyWindows(song_seconds=WEEK)
    tracks = [_track("a"), _track("b"), _track("c")]
    snapshot = _snapshot({"b": NOW - HOUR})
    assert _ids(gate_tracks(tracks, snapshot, windows)) == ["a", "c"]


def test_gate_tracks_fallback_when_all_recent() -> None:
    """gate_tracks returns the ungated list when every track is within the window."""
    windows = RecencyWindows(song_seconds=WEEK)
    tracks = [_track("a"), _track("b")]
    snapshot = _snapshot({"a": NOW - HOUR, "b": NOW - 2 * HOUR})
    assert _ids(gate_tracks(tracks, snapshot, windows)) == ["a", "b"]


def test_spaces_adjacent_same_artist() -> None:
    """The assembled batch never places two same-artist tracks directly adjacent."""
    windows = RecencyWindows(song_seconds=0)  # gate off; test ordering only
    source = _artist_source(
        [("a1", "A"), ("a2", "A"), ("a3", "A"), ("b1", "B"), ("c1", "C")],
    )
    result = allocate_refill(
        [source], slots=5, pool_keys=set(), snapshot=_snapshot(), windows=windows
    )
    artists = _artists(result)
    assert len(result) == 5  # spacing reorders, never drops
    assert all(artists[i] != artists[i + 1] for i in range(len(artists) - 1))


def test_seam_avoids_preceding_artist() -> None:
    """The first added track is kept clear of the artist that plays right before the batch."""
    windows = RecencyWindows(song_seconds=0)
    source = _artist_source([("a1", "A"), ("b1", "B"), ("c1", "C")])
    result = allocate_refill(
        [source],
        slots=3,
        pool_keys=set(),
        snapshot=_snapshot(),
        windows=windows,
        preceding_artists={"a"},
    )
    assert len(result) == 3
    assert _artists(result)[0] != "A"


def test_artist_recency_deprioritized() -> None:
    """A dynamic candidate whose artist is within the artist window sorts behind fresh ones."""
    windows = RecencyWindows(song_seconds=0, artist_seconds=1800)
    source = _artist_source([("r1", "Recent"), ("f1", "Fresh")], fill_mode=DynamicFillMode.DYNAMIC)
    snapshot = _snapshot(artists_played={"Recent": NOW - 600})
    result = allocate_refill([source], slots=2, pool_keys=set(), snapshot=snapshot, windows=windows)
    # the fresh-artist track leads even though it appears later in the candidate list
    assert _artists(result) == ["Fresh", "Recent"]


def test_artist_recency_not_hard_excluded() -> None:
    """A within-window artist is only nudged back, never dropped (single-artist stations still play)."""
    windows = RecencyWindows(song_seconds=0, artist_seconds=1800)
    source = _artist_source([("a1", "A"), ("a2", "A")], fill_mode=DynamicFillMode.DYNAMIC)
    snapshot = _snapshot(artists_played={"A": NOW - 600})
    result = allocate_refill([source], slots=5, pool_keys=set(), snapshot=snapshot, windows=windows)
    assert len(result) == 2  # both kept despite the artist being recently heard


@pytest.mark.asyncio
async def test_fill_reconciles_after_smart_fade_reordering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reordering a refill must not skip finite-source bookkeeping."""
    queues = MagicMock()
    pool = ManagedPool(queues)
    queue = MagicMock(queue_id="q1", current_index=None, smart_fades_active=True)
    tail = _artist_track("tail", "Tail Artist")
    queue_data = SimpleNamespace(
        queue=queue,
        userid=None,
        items=[SimpleNamespace(media_item=tail)],
    )

    queues.queue_data_or_none.return_value = queue_data
    queues.recency_windows.return_value = RecencyWindows()
    queues.mass.music.recency.snapshot = AsyncMock(return_value=_snapshot())

    source = _source(["a", "b"], fill_mode=DynamicFillMode.TRACKS)
    pool._collect_sources = AsyncMock(return_value=[source])  # type: ignore[method-assign]
    reconcile = AsyncMock()
    pool._reconcile_tracks = reconcile  # type: ignore[method-assign]

    reordered = list(reversed(source.candidates))
    order_tracks = AsyncMock(return_value=reordered)
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.managed_pool.order_tracks",
        order_tracks,
    )

    result = await pool.fill("q1", is_initial=False)

    assert _tracks(result) == reordered

    order_call = order_tracks.await_args
    assert order_call is not None
    assert order_call.kwargs["preceding_track"] is tail

    reconcile.assert_awaited_once()
    call = reconcile.await_args
    assert call is not None
    assert _tracks(call.args[2]) == reordered


@pytest.mark.asyncio
async def test_fill_keeps_the_picked_order_without_planned_fades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smart crossfade that plans no transitions has nothing to order a refill for."""
    queues = MagicMock()
    queues.mass.streams.plans_smart_fades = lambda queue_id: queue_id != "q1"
    pool = ManagedPool(queues)
    queue = MagicMock(queue_id="q1", current_index=None, smart_fades_active=True)
    queues.queue_data_or_none.return_value = SimpleNamespace(queue=queue, userid=None, items=[])
    queues.recency_windows.return_value = RecencyWindows()
    queues.mass.music.recency.snapshot = AsyncMock(return_value=_snapshot())
    source = _source(["a", "b"], fill_mode=DynamicFillMode.TRACKS)
    pool._collect_sources = AsyncMock(return_value=[source])  # type: ignore[method-assign]
    pool._reconcile_tracks = AsyncMock()  # type: ignore[method-assign]
    order_tracks = AsyncMock()
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.managed_pool.order_tracks", order_tracks
    )

    result = await pool.fill("q1", is_initial=False)

    order_tracks.assert_not_awaited()
    assert _tracks(result) == list(source.candidates)


@pytest.mark.asyncio
async def test_fill_appends_the_batch_of_an_ordered_playlist_as_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The only source ordering its own batches is neither gated, reordered nor cut to the slots."""
    queues = MagicMock()
    pool = ManagedPool(queues)
    queue = MagicMock(queue_id="q1", current_index=None, smart_fades_active=True)
    playlist = Playlist(
        item_id="ordered", provider="library", name="Albums", provider_mappings=set()
    )
    playlist.is_dynamic = True
    queue_data = SimpleNamespace(
        queue=queue, userid=None, items=[], source_items=[playlist], keeps_order=False
    )
    queues.queue_data_or_none.return_value = queue_data
    queues.recency_windows.return_value = RecencyWindows()
    batch = [_track(f"t{i}") for i in range(30)]
    queues.mass.music.recency.snapshot = AsyncMock(return_value=_snapshot({"t0": NOW - HOUR}))
    queues.mass.music.playlists.keeps_track_order = AsyncMock(return_value=True)
    pool._fetch_dynamic = AsyncMock(return_value=batch)  # type: ignore[method-assign]
    order_tracks = AsyncMock()
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.managed_pool.order_tracks", order_tracks
    )

    result = await pool.fill("q1", is_initial=False)

    assert _tracks(result) == batch
    assert queue_data.keeps_order is True
    order_tracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_rotates_only_tracks_held_back() -> None:
    """A singleton's track within the gap rotates to the back; one heard this week keeps its place."""
    pool = ManagedPool(MagicMock())
    source = _source(["heard", "hot", "fresh", "taken"])
    mat = _MaterializedSource(
        media_item=source.media_item,
        multiplicity=1,
        tracks=deque(source.candidates),
        dispatched=set(),
        fully_paged=True,
    )
    pool._materialized["q1"] = {"test://track/seed": mat}
    snapshot = _snapshot({"heard": NOW - 2 * DAY, "hot": NOW - HOUR})
    windows = RecencyWindows(song_seconds=WEEK, duplicate_gap_seconds=GAP)

    await pool._reconcile_tracks("q1", [source], [ResolvedItem(_track("taken"))], snapshot, windows)

    assert _ids(list(mat.tracks)) == ["heard", "fresh", "hot"]
    assert mat.dispatched == {"taken"}
