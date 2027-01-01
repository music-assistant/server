"""Tests for the radio_playlist provider's track generation (base + similar assembly)."""

from __future__ import annotations

import math
from types import MethodType
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import UnsupportedFeaturedException

from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.cache.constants import BYPASS_CACHE
from music_assistant.controllers.music.constants import (
    DYNAMIC_RADIO_DYNAMIC_TARGET,
    RADIO_TRACK_MAX_DURATION_SECS,
)
from music_assistant.helpers.track_filter import track_filter
from music_assistant.providers.radio_playlist import (
    SHORT_TOP_UP_CACHE_EXPIRATION,
    SIMILAR_TRACKS_TOP_UP_SIZE,
    TOP_UP_CACHE_EXPIRATION,
    RadioPlaylistProvider,
)

if TYPE_CHECKING:
    from music_assistant import MusicAssistant


def _track(item_id: str, duration: int = 200, popularity: int | None = None) -> MagicMock:
    track = MagicMock()
    track.item_id = item_id
    track.provider = "test"
    track.uri = f"test://track/{item_id}"
    track.name = f"Track {item_id}"
    track.duration = duration
    track.media_type = MediaType.TRACK
    track.metadata.popularity = popularity
    return track


def _seed(media_type: MediaType, item_id: str) -> MagicMock:
    item = MagicMock()
    item.media_type = media_type
    item.item_id = item_id
    item.provider = "test"
    item.uri = f"test://{media_type.value}/{item_id}"
    return item


def _make_provider(
    base_tracks_by_seed: dict[str, list[MagicMock]], similar: list[MagicMock]
) -> RadioPlaylistProvider:
    """Build a provider with the queue's track resolution + similar lookups stubbed out."""
    prov = RadioPlaylistProvider.__new__(RadioPlaylistProvider)
    mass = MagicMock()
    mass.music.tracks.similar_tracks = AsyncMock(return_value=similar)
    mass.player_queues.get_tracks_for_playback = AsyncMock(
        side_effect=lambda item: base_tracks_by_seed.get(item.item_id, [])
    )
    prov.mass = cast("MusicAssistant", mass)
    return prov


@pytest.mark.asyncio
async def test_no_seeds_raises() -> None:
    """An empty seed list raises UnsupportedFeaturedException."""
    prov = _make_provider({}, [])
    with pytest.raises(UnsupportedFeaturedException):
        await prov.get_dynamic_tracks([])


@pytest.mark.asyncio
async def test_seed_with_no_base_tracks_raises() -> None:
    """When all seeds yield zero base tracks, raises UnsupportedFeaturedException."""
    seed = _seed(MediaType.ALBUM, "1")
    prov = _make_provider({"1": []}, [])
    with pytest.raises(UnsupportedFeaturedException):
        await prov.get_dynamic_tracks([seed])


@pytest.mark.asyncio
async def test_long_tracks_are_filtered() -> None:
    """Tracks longer than the max-duration threshold are dropped from candidates."""
    seed = _seed(MediaType.TRACK, "s1")
    base = _track("s1")
    short = _track("short", duration=100)
    long_track = _track("long", duration=RADIO_TRACK_MAX_DURATION_SECS + 1)
    prov = _make_provider({"s1": [base]}, [short, long_track])

    result = await prov.get_dynamic_tracks([seed], target_size=10)
    ids = {t.item_id for t in result}
    assert "short" in ids
    assert "long" not in ids


@pytest.mark.asyncio
async def test_include_base_tracks_emits_seed_track() -> None:
    """include_base_tracks=True ensures at least one base track is in the output."""
    seed = _seed(MediaType.TRACK, "s1")
    base = _track("s1")
    similar = [_track(f"sim{i}") for i in range(5)]
    prov = _make_provider({"s1": [base]}, similar)

    result = await prov.get_dynamic_tracks([seed], include_base_tracks=True, target_size=5)
    assert any(t.item_id == "s1" for t in result)


@pytest.mark.asyncio
async def test_exclude_base_tracks_omits_seed_track() -> None:
    """include_base_tracks=False keeps only similar tracks in the output."""
    seed = _seed(MediaType.TRACK, "s1")
    base = _track("s1")
    similar = [_track(f"sim{i}") for i in range(5)]
    prov = _make_provider({"s1": [base]}, similar)

    result = await prov.get_dynamic_tracks([seed], include_base_tracks=False, target_size=5)
    assert all(t.item_id != "s1" for t in result)
    assert len(result) == 5


@pytest.mark.asyncio
async def test_multiple_seeds_dedup_base_tracks() -> None:
    """Duplicate base tracks across seeds are deduplicated before sampling."""
    seed_a = _seed(MediaType.ALBUM, "a")
    seed_b = _seed(MediaType.ALBUM, "b")
    shared = _track("shared")
    prov = _make_provider(
        {"a": [shared, _track("a-only")], "b": [shared, _track("b-only")]},
        [],
    )
    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)
    similar_tracks.side_effect = lambda item_id, _provider, **_kwargs: [
        _track(f"similar-{item_id}")
    ]

    await prov.get_dynamic_tracks([seed_a, seed_b], target_size=5)
    # Three unique base tracks remain after deduplication, each with a successful direct lookup.
    assert similar_tracks.call_count == 3


@pytest.mark.asyncio
async def test_cross_provider_lookup_only_retries_without_usable_results() -> None:
    """A cross-provider lookup is only used when the direct lookup has no usable result."""
    seed = _seed(MediaType.ALBUM, "seed")
    direct_base = _track("direct")
    fallback_base = _track("fallback")
    filtered_base = _track("filtered")
    prov = _make_provider({"seed": [direct_base, fallback_base, filtered_base]}, [])
    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)

    def get_similar(
        item_id: str, _provider: str, *, allow_lookup: bool, **_kwargs: Any
    ) -> list[MagicMock]:
        if item_id == "direct":
            return [_track("direct-result")]
        if item_id == "filtered":
            return (
                [_track("filtered-fallback")]
                if allow_lookup
                else [_track("too-long", RADIO_TRACK_MAX_DURATION_SECS + 1)]
            )
        if allow_lookup:
            return [_track("fallback-result")]
        return []

    similar_tracks.side_effect = get_similar

    result = await prov.get_dynamic_tracks([seed], target_size=5)

    lookups = [
        (call.args[0], call.kwargs["allow_lookup"]) for call in similar_tracks.await_args_list
    ]
    assert ("direct", False) in lookups
    assert ("direct", True) not in lookups
    assert ("fallback", False) in lookups
    assert ("fallback", True) in lookups
    assert ("filtered", False) in lookups
    assert ("filtered", True) in lookups
    assert {track.item_id for track in result} == {
        "direct-result",
        "fallback-result",
        "filtered-fallback",
    }


@pytest.mark.asyncio
async def test_artist_seed_uses_top_tracks_not_full_resolution() -> None:
    """An artist seed samples base tracks via top_tracks; other seeds still go through the queue."""
    artist_seed = _seed(MediaType.ARTIST, "art1")
    album_seed = _seed(MediaType.ALBUM, "alb1")
    prov = _make_provider({"alb1": [_track("albtrack1")]}, [])
    prov.mass.music.artists.top_tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track("top1")]
    )

    await prov.get_dynamic_tracks([artist_seed, album_seed], target_size=5)

    prov.mass.music.artists.top_tracks.assert_awaited_once_with("art1", "test", limit=None)
    get_tracks_for_playback = cast("Any", prov.mass.player_queues.get_tracks_for_playback)
    called_item_ids = [call.args[0].item_id for call in get_tracks_for_playback.await_args_list]
    assert called_item_ids == ["alb1"]


@pytest.mark.asyncio
async def test_artist_seed_without_top_tracks_falls_back() -> None:
    """An artist whose providers yield no top tracks seeds via the plain tracks listing."""
    artist_seed = _seed(MediaType.ARTIST, "art1")
    prov = _make_provider({}, [_track("sim1")])
    prov.mass.music.artists.top_tracks = AsyncMock(return_value=[])  # type: ignore[method-assign]
    prov.mass.music.artists.tracks = AsyncMock(  # type: ignore[method-assign]
        return_value=[_track("full1")]
    )

    result = await prov.get_dynamic_tracks([artist_seed], include_base_tracks=True, target_size=5)

    prov.mass.music.artists.tracks.assert_awaited_once_with("art1", "test", limit=None)
    cast("Any", prov.mass.player_queues.get_tracks_for_playback).assert_not_awaited()
    assert any(t.item_id == "full1" for t in result)


@pytest.mark.asyncio
async def test_similar_lookup_failure_keeps_base_tracks() -> None:
    """When no provider supports similar tracks, base tracks still carry the playlist."""
    seed = _seed(MediaType.TRACK, "s1")
    prov = _make_provider({"s1": [_track("s1")]}, [])
    cast("Any", prov.mass.music.tracks.similar_tracks).side_effect = UnsupportedFeaturedException(
        "no similar provider"
    )
    result = await prov.get_dynamic_tracks([seed], include_base_tracks=True, target_size=5)
    assert any(t.item_id == "s1" for t in result)


@pytest.mark.asyncio
async def test_single_track_seed_walks_the_similarity_graph() -> None:
    """A single track seed fetches similars along a walk instead of only for the seed itself."""
    seed = _seed(MediaType.TRACK, "s1")
    similar = [_track(f"sim{i}") for i in range(10)]
    prov = _make_provider({"s1": [_track("s1")]}, similar)

    await prov.get_dynamic_tracks([seed], include_base_tracks=False)

    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)
    called_item_ids = [call.args[0] for call in similar_tracks.await_args_list]
    assert similar_tracks.await_count == 5
    assert called_item_ids[0] == "s1"
    assert all(item_id.startswith("sim") for item_id in called_item_ids[1:])


@pytest.mark.asyncio
async def test_single_track_seed_draws_from_neighborhood() -> None:
    """The batch for a single track seed includes tracks similar to the seed's similar tracks."""
    seed = _seed(MediaType.TRACK, "s1")
    first_hop = [_track(f"sim{i}") for i in range(5)]
    second_hop = {f"sim{i}": [_track(f"sim{i}-a"), _track(f"sim{i}-b")] for i in range(5)}
    prov = _make_provider({"s1": [_track("s1")]}, first_hop)

    async def _similar(item_id: str, _provider: str, **_kwargs: Any) -> list[MagicMock]:
        return second_hop.get(item_id, first_hop)

    prov.mass.music.tracks.similar_tracks = AsyncMock(side_effect=_similar)  # type: ignore[method-assign]

    result = await prov.get_dynamic_tracks([seed], include_base_tracks=False, target_size=50)

    second_hop_ids = {t.item_id for tracks in second_hop.values() for t in tracks}
    assert {t.item_id for t in result} & second_hop_ids


@pytest.mark.asyncio
async def test_multiple_track_seeds_skip_neighborhood_widening() -> None:
    """Multiple seeds already vary the base sample, so no extra similar lookup happens."""
    seed_a = _seed(MediaType.TRACK, "a")
    seed_b = _seed(MediaType.TRACK, "b")
    prov = _make_provider({"a": [_track("a")], "b": [_track("b")]}, [_track("x")])

    await prov.get_dynamic_tracks([seed_a, seed_b], include_base_tracks=False)

    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)
    called_item_ids = {call.args[0] for call in similar_tracks.await_args_list}
    assert called_item_ids == {"a", "b"}


@pytest.mark.asyncio
async def test_lookups_use_the_cache_inside_a_bypassing_caller() -> None:
    """A caller's cache bypass does not reach the seed and similar-track lookups."""
    seen_bypass: list[bool] = []

    async def _seed_tracks(_item: MagicMock) -> list[MagicMock]:
        seen_bypass.append(BYPASS_CACHE.get())
        return [_track("b1")]

    async def _similar(*_args: Any, **_kwargs: Any) -> list[MagicMock]:
        seen_bypass.append(BYPASS_CACHE.get())
        return [_track("sim1")]

    prov = _make_provider({}, [])
    mass = cast("MagicMock", prov.mass)
    mass.player_queues.get_tracks_for_playback = AsyncMock(side_effect=_seed_tracks)
    mass.music.tracks.similar_tracks = AsyncMock(side_effect=_similar)
    mass.cache.handle_refresh = MethodType(CacheController.handle_refresh, mass.cache)

    async with mass.cache.handle_refresh(True):
        await prov.get_dynamic_tracks([_seed(MediaType.PLAYLIST, "p1")])

    assert seen_bypass == [False, False]


@pytest.mark.parametrize("rejected", [{"b1", "b2"}, {"b0", "b1", "b2", "b3", "b4"}])
@pytest.mark.asyncio
async def test_filtered_base_tracks_stay_seeds_but_leave_the_result(rejected: set[str]) -> None:
    """Every sampled base track gets a lookup; those the track filter rejects are not returned."""
    seed = _seed(MediaType.PLAYLIST, "p1")
    base_ids = [f"b{index}" for index in range(5)]
    prov = _make_provider({"p1": [_track(item_id) for item_id in base_ids]}, [])
    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)
    similar_tracks.side_effect = lambda item_id, _provider, **_kwargs: [
        _track(f"{item_id}-similar")
    ]

    with track_filter(lambda track: track.item_id not in rejected):
        result = await prov.get_dynamic_tracks([seed], include_base_tracks=True, target_size=25)

    assert {call.args[0] for call in similar_tracks.await_args_list} == set(base_ids)
    result_ids = {track.item_id for track in result}
    assert not result_ids & rejected
    assert set(base_ids) - rejected <= result_ids
    assert {f"{item_id}-similar" for item_id in base_ids} <= result_ids


@pytest.mark.asyncio
async def test_rejected_base_tracks_stay_when_nothing_else_is_left() -> None:
    """Without similar tracks, base tracks the filter rejects are returned rather than nothing."""
    seed = _seed(MediaType.ALBUM, "a1")
    base_ids = [f"b{index}" for index in range(3)]
    prov = _make_provider({"a1": [_track(item_id) for item_id in base_ids]}, [])

    with track_filter(lambda _track: False):
        result = await prov.get_dynamic_tracks([seed], include_base_tracks=True, target_size=25)

    assert {track.item_id for track in result} == set(base_ids)


@pytest.mark.parametrize("base_count", [5, 2])
@pytest.mark.asyncio
async def test_each_seed_supplies_at_most_its_share(base_count: int) -> None:
    """Each seed supplies at most an even share of the batch's similar tracks."""
    seed = _seed(MediaType.PLAYLIST, "p1")
    base_ids = [f"b{index}" for index in range(base_count)]
    prov = _make_provider({"p1": [_track(item_id) for item_id in base_ids]}, [])
    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)
    similar_tracks.side_effect = lambda item_id, _provider, **_kwargs: [
        _track(f"{item_id}-similar-{index}") for index in range(25)
    ]

    result = await prov.get_dynamic_tracks([seed], target_size=DYNAMIC_RADIO_DYNAMIC_TARGET)

    share = math.ceil(DYNAMIC_RADIO_DYNAMIC_TARGET / base_count)
    for item_id in base_ids:
        assert sum(track.item_id.startswith(f"{item_id}-") for track in result) <= share
    assert len(result) == min(share * base_count, DYNAMIC_RADIO_DYNAMIC_TARGET)


@pytest.mark.asyncio
async def test_seeds_without_similar_tracks_leave_their_share_to_the_others() -> None:
    """Seeds that find no similar tracks do not shrink the batch."""
    seed = _seed(MediaType.PLAYLIST, "p1")
    base_ids = [f"b{index}" for index in range(5)]
    prov = _make_provider({"p1": [_track(item_id) for item_id in base_ids]}, [])
    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)
    similar_tracks.side_effect = lambda item_id, _provider, **_kwargs: (
        [_track(f"{item_id}-similar-{index}") for index in range(25)]
        if item_id in {"b0", "b1"}
        else []
    )

    result = await prov.get_dynamic_tracks([seed], target_size=DYNAMIC_RADIO_DYNAMIC_TARGET)

    assert len(result) == DYNAMIC_RADIO_DYNAMIC_TARGET


@pytest.mark.asyncio
async def test_larger_target_collects_a_larger_batch() -> None:
    """A caller asking for more similar tracks than a batch holds gets a larger batch."""
    seed = _seed(MediaType.PLAYLIST, "p1")
    base_ids = [f"b{index}" for index in range(5)]
    prov = _make_provider({"p1": [_track(item_id) for item_id in base_ids]}, [])
    similar_tracks = cast("Any", prov.mass.music.tracks.similar_tracks)
    similar_tracks.side_effect = lambda item_id, _provider, **_kwargs: [
        _track(f"{item_id}-similar-{index}") for index in range(25)
    ]

    result = await prov.get_dynamic_tracks([seed], target_size=50)

    assert len(result) == 50


@pytest.mark.asyncio
async def test_least_popular_quarter_of_similar_tracks_is_dropped() -> None:
    """The least popular quarter of the similar tracks is left out, unrated tracks are kept."""
    seed = _seed(MediaType.ALBUM, "a1")
    rated = [_track(f"rated{popularity}", popularity=popularity) for popularity in range(1, 21)]
    unrated = [_track(f"unrated{index}") for index in range(3)]
    prov = _make_provider({"a1": [_track("b1")]}, [*rated, *unrated])

    result = await prov.get_dynamic_tracks([seed], target_size=50)

    assert {track.item_id for track in result} == {
        *(f"rated{popularity}" for popularity in range(6, 21)),
        *(f"unrated{index}" for index in range(3)),
    }


@pytest.mark.asyncio
async def test_few_popularities_keep_all_similar_tracks() -> None:
    """Fewer than four similar tracks with a popularity are all kept."""
    seed = _seed(MediaType.ALBUM, "a1")
    similar = [
        _track("low", popularity=1),
        _track("mid", popularity=50),
        _track("high", popularity=90),
        _track("unrated"),
    ]
    prov = _make_provider({"a1": [_track("b1")]}, similar)

    result = await prov.get_dynamic_tracks([seed], target_size=50)

    assert {track.item_id for track in result} == {"low", "mid", "high", "unrated"}


@pytest.mark.asyncio
async def test_single_track_walk_drops_least_popular_quarter() -> None:
    """The similar tracks a single track seed's walk collects lose their least popular quarter."""
    seed = _seed(MediaType.TRACK, "s1")
    rated = [_track(f"rated{popularity}", popularity=popularity) for popularity in range(1, 21)]
    prov = _make_provider({"s1": [_track("s1")]}, [*rated, _track("unrated")])

    result = await prov.get_dynamic_tracks([seed], target_size=50)

    assert {track.item_id for track in result} == {
        *(f"rated{popularity}" for popularity in range(6, 21)),
        "unrated",
    }


@pytest.mark.parametrize("seed_heard", [False, True])
@pytest.mark.asyncio
async def test_track_mix_lists_heard_tracks_behind_the_others(seed_heard: bool) -> None:
    """The playlist of a single track seed fills up with the tracks the filter rejects."""
    heard = {"heard", "s1"} if seed_heard else {"heard"}
    prov = _make_provider({"s1": [_track("s1")]}, [_track("heard"), _track("fresh")])
    cast("Any", prov.mass.music).get_item_by_uri = AsyncMock(
        return_value=_seed(MediaType.TRACK, "s1")
    )

    with track_filter(lambda track: track.item_id not in heard):
        result = await prov.get_playlist_tracks("test://track/s1")

    ids = [track.item_id for track in result]
    assert ids == (["fresh", "s1", "heard"] if seed_heard else ["s1", "fresh", "heard"])


@pytest.mark.asyncio
async def test_rejected_tracks_only_fill_the_room_that_is_left() -> None:
    """Tracks the filter rejects never push out others or make the batch larger."""
    seed = _seed(MediaType.TRACK, "s1")
    similar = [_track(f"{state}{index}") for index in range(8) for state in ("fresh", "heard")]
    prov = _make_provider({"s1": [_track("s1")]}, similar)

    with track_filter(lambda track: track.item_id.startswith("fresh")):
        full = await prov.get_dynamic_tracks([seed], target_size=8, fill_with_rejected=True)
        short = await prov.get_dynamic_tracks([seed], target_size=10, fill_with_rejected=True)

    fresh_ids = {f"fresh{index}" for index in range(8)}
    assert {track.item_id for track in full} == fresh_ids
    assert len(full) == 8
    assert {track.item_id for track in short[:8]} == fresh_ids
    assert len(short) == 10


@pytest.mark.parametrize(
    ("media_type", "fill_with_rejected"),
    [(MediaType.TRACK, False), (MediaType.ALBUM, True)],
)
@pytest.mark.asyncio
async def test_rejected_tracks_stay_out_of_other_batches(
    media_type: MediaType, fill_with_rejected: bool
) -> None:
    """Without the option, or for a seed that is not a track, rejected tracks are left out."""
    seed = _seed(media_type, "s1")
    prov = _make_provider({"s1": [_track("s1")]}, [_track("heard"), _track("fresh")])

    with track_filter(lambda track: track.item_id == "fresh"):
        result = await prov.get_dynamic_tracks(
            [seed], include_base_tracks=True, fill_with_rejected=fill_with_rejected
        )

    assert [track.item_id for track in result] == ["fresh"]


def _add_metadata_source(prov: RadioPlaylistProvider) -> MagicMock:
    """Give the provider a metadata source and an empty cache, returning its task helper."""
    mass = cast("Any", prov.mass)
    mass.get_providers_supporting_feature = MagicMock(return_value=[MagicMock()])
    mass.cache.get = AsyncMock(return_value=None)
    mass.create_task = MagicMock(side_effect=lambda coro, **_kwargs: coro.close())
    prov.config = MagicMock(instance_id="radio_playlist")
    return cast("MagicMock", mass.create_task)


@pytest.mark.parametrize(("similar_count", "lookups"), [(9, 1), (10, 0)])
@pytest.mark.asyncio
async def test_only_a_seed_with_few_similar_tracks_is_topped_up(
    similar_count: int, lookups: int
) -> None:
    """Heard tracks count as similar tracks, the seed itself does not."""
    seed_track = _track("s1")
    similar = [seed_track, *(_track(f"sim{index}") for index in range(similar_count))]
    prov = _make_provider({"s1": [seed_track]}, similar)
    create_task = _add_metadata_source(prov)
    cast("Any", prov.mass.music).get_item_by_uri = AsyncMock(
        return_value=_seed(MediaType.TRACK, "s1")
    )

    with track_filter(lambda track: track.item_id == "sim0"):
        await prov.get_playlist_tracks("test://track/s1")

    assert create_task.call_count == lookups


@pytest.mark.asyncio
async def test_heard_top_up_tracks_come_behind_the_others() -> None:
    """The track filter orders the extra tracks like the similar tracks, long ones are left out."""
    seed = _seed(MediaType.TRACK, "s1")
    prov = _make_provider({"s1": [_track("s1")]}, [_track("heard1"), _track("fresh1")])
    create_task = _add_metadata_source(prov)
    cast("Any", prov.mass.cache).get.return_value = [
        _track("heard2"),
        _track("fresh2"),
        _track("fresh3", duration=RADIO_TRACK_MAX_DURATION_SECS + 1),
    ]

    with track_filter(lambda track: track.item_id.startswith("fresh")):
        result = await prov.get_dynamic_tracks([seed], fill_with_rejected=True, top_up_similar=True)

    ids = [track.item_id for track in result]
    assert set(ids[:2]) == {"fresh1", "fresh2"}
    assert set(ids[2:]) == {"heard1", "heard2"}
    create_task.assert_not_called()


@pytest.mark.parametrize(
    ("found", "expiration"),
    [
        (SIMILAR_TRACKS_TOP_UP_SIZE, TOP_UP_CACHE_EXPIRATION),
        (SIMILAR_TRACKS_TOP_UP_SIZE - 1, SHORT_TOP_UP_CACHE_EXPIRATION),
        (0, SHORT_TOP_UP_CACHE_EXPIRATION),
    ],
)
@pytest.mark.asyncio
async def test_a_short_top_up_answer_is_looked_up_again_after_a_day(
    found: int, expiration: int
) -> None:
    """Only an answer with the wanted number of extra tracks is kept for the full time."""
    seed = _seed(MediaType.TRACK, "s1")
    prov = _make_provider({"s1": [_track("s1")]}, [_track("sim")])
    create_task = _add_metadata_source(prov)
    lookups: list[Any] = []
    create_task.side_effect = lambda coro, **_kwargs: lookups.append(coro)
    mass = cast("Any", prov.mass)
    source = mass.get_providers_supporting_feature.return_value[0]
    source.get_similar_tracks = AsyncMock(
        return_value=[_track(f"extra{index}") for index in range(found)]
    )
    mass.cache.set = AsyncMock()

    await prov.get_dynamic_tracks([seed], top_up_similar=True)
    await lookups[0]

    assert mass.cache.set.await_args.kwargs["expiration"] == expiration


@pytest.mark.parametrize(
    ("media_types", "top_up_similar"),
    [
        ([MediaType.TRACK], False),
        ([MediaType.ALBUM], True),
        ([MediaType.TRACK, MediaType.TRACK], True),
    ],
)
@pytest.mark.asyncio
async def test_other_batches_are_not_topped_up(
    media_types: list[MediaType], top_up_similar: bool
) -> None:
    """Without the option, or for anything but one track, no extra tracks are looked up."""
    seeds = [_seed(media_type, f"s{index}") for index, media_type in enumerate(media_types)]
    prov = _make_provider({seed.item_id: [_track(seed.item_id)] for seed in seeds}, [_track("x")])
    create_task = _add_metadata_source(prov)

    await prov.get_dynamic_tracks(
        cast("Any", seeds), include_base_tracks=True, top_up_similar=top_up_similar
    )

    create_task.assert_not_called()
    cast("Any", prov.mass.cache.get).assert_not_awaited()
