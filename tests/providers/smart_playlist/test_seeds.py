"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

import random
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientResponseError, RequestInfo
from music_assistant_models.enums import (
    MediaType,
)
from music_assistant_models.errors import (
    MediaNotFoundError,
)

from music_assistant.providers.radio_playlist import RadioPlaylistProvider
from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    SmartPlaylistRules,
)
from tests.providers.smart_playlist.helpers import (
    _make_mock_track,
)


@pytest.mark.asyncio
async def test_seed_mode_uses_tracks_from_seeds() -> None:
    """When any seed URI is set, evaluator collects tracks via _tracks_from_seeds."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    similar_tracks = [_make_mock_track("10", "library://track/10")]
    cast("Any", plugin)._tracks_from_seeds = AsyncMock(return_value=similar_tracks)
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[])

    rules = SmartPlaylistRules(
        seed_artist_uris=["library://artist/5"],
        seed_album_uris=["library://album/9"],
        limit=10,
    )
    result = await plugin._evaluate_rules(rules)

    cast("Any", plugin)._tracks_from_seeds.assert_awaited_once()
    awaited_args = cast("Any", plugin)._tracks_from_seeds.await_args
    assert awaited_args.args[0] == ["library://artist/5", "library://album/9"]
    assert awaited_args.kwargs["target_size"] == 10
    assert awaited_args.kwargs["is_dynamic"] is True
    cast("Any", plugin)._get_library_tracks.assert_not_awaited()
    assert len(result) == 1


def _radio_track(item_id: str, duration: int = 200) -> MagicMock:
    """Build a minimal mock track usable by the real RadioPlaylistProvider generator."""
    track = MagicMock()
    track.item_id = item_id
    track.provider = "test"
    track.uri = f"test://track/{item_id}"
    track.name = f"Track {item_id}"
    track.duration = duration
    track.metadata.popularity = None
    return track


def _real_radio_provider(mass: MagicMock) -> RadioPlaylistProvider:
    """Build a real RadioPlaylistProvider bound to a mocked mass, without full provider setup."""
    prov = RadioPlaylistProvider.__new__(RadioPlaylistProvider)
    prov.mass = mass
    return prov


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup_error",
    [
        None,
        MediaNotFoundError("missing seed"),
        ClientResponseError(MagicMock(spec=RequestInfo), (), status=503),
    ],
)
async def test_tracks_from_seeds_pools_base_and_similar(lookup_error: Exception | None) -> None:
    """_tracks_from_seeds accumulates a seed's endless-mix batches, deduped, in call order."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    seed = _make_mock_track("seed", "library://track/seed")
    base = _make_mock_track("base", "library://track/base")
    sim1 = _make_mock_track("sim1", "library://track/sim1")
    sim2 = _make_mock_track("sim2", "library://track/sim2")

    ctrl = MagicMock()
    ctrl.get = AsyncMock(side_effect=[lookup_error, seed] if lookup_error else [seed])
    mass.music.get_controller = MagicMock(return_value=ctrl)

    radio_prov = MagicMock()
    radio_prov.get_dynamic_tracks = AsyncMock(return_value=[base, sim1, sim2])
    mass.get_provider = MagicMock(return_value=radio_prov)

    bad_seeds = ["not-a-uri", "library://track/9"] if lookup_error else []
    result = await plugin._tracks_from_seeds(
        [*bad_seeds, "library://track/10"], target_size=10, is_dynamic=True
    )

    first_call = radio_prov.get_dynamic_tracks.await_args_list[0]
    assert first_call.args[0] == [seed]
    assert first_call.kwargs["include_base_tracks"] is True
    assert first_call.kwargs["target_size"] == 10

    ids = [track.item_id for track in result]
    assert ids == ["base", "sim1", "sim2"]
    # the mock returns the same batch every call, so it stops after two batches add nothing new
    assert radio_prov.get_dynamic_tracks.await_count == 3


@pytest.mark.asyncio
async def test_tracks_from_seeds_samples_evenly_across_seeds() -> None:
    """A large seed must not crowd the pool: each seed contributes evenly (round-robin)."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    seed_a = _make_mock_track("seed_a", "library://track/seed_a")
    seed_b = _make_mock_track("seed_b", "library://track/seed_b")
    base_a = _make_mock_track("base_a", "library://track/base_a")
    base_b = _make_mock_track("base_b", "library://track/base_b")
    # Seed A's endless mix yields far more tracks than seed B's; the round-robin interleave
    # must still let B contribute before A's pool is exhausted.
    a_batch = [
        base_a,
        *(_make_mock_track(f"a_sim_{i}", f"library://track/a_sim_{i}") for i in range(30)),
    ]
    b_batch = [base_b, _make_mock_track("b_sim_0", "library://track/b_sim_0")]
    batches = {seed_a: a_batch, seed_b: b_batch}

    ctrl = MagicMock()
    ctrl.get = AsyncMock(side_effect=[seed_a, seed_b])
    mass.music.get_controller = MagicMock(return_value=ctrl)

    radio_prov = MagicMock()
    radio_prov.get_dynamic_tracks = AsyncMock(
        side_effect=lambda seeds, **_kwargs: batches[seeds[0]]
    )
    mass.get_provider = MagicMock(return_value=radio_prov)

    result = await plugin._tracks_from_seeds(
        ["library://track/seed_a", "library://track/seed_b"], target_size=4, is_dynamic=True
    )

    ids = {track.item_id for track in result}
    # seed B's tracks must survive even though seed A dwarfs it
    assert "base_b" in ids
    assert "b_sim_0" in ids
    assert "base_a" in ids
    # round-robin, not concatenation: A and B alternate at the head of the pool
    head = [track.item_id for track in result[:2]]
    assert head == ["base_a", "base_b"]


@pytest.mark.asyncio
async def test_tracks_from_seeds_single_batch_meets_dynamic_target() -> None:
    """A single endless-mix batch already meeting the target stops after one round."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # a playlist seed is the realistic multi-track case; a track seed resolves to just itself
    seed = _make_mock_track("seed", "library://playlist/seed")
    seed.media_type = MediaType.PLAYLIST
    ctrl = MagicMock()
    ctrl.get = AsyncMock(return_value=seed)
    mass.music.get_controller = MagicMock(return_value=ctrl)

    base_tracks = [_radio_track(f"base_{i}") for i in range(40)]
    mass.player_queues.get_tracks_for_playback = AsyncMock(return_value=base_tracks)
    mass.music.tracks.similar_tracks = AsyncMock(
        side_effect=lambda item_id, _provider, **_kwargs: [
            _radio_track(f"{item_id}_sim_{i}") for i in range(25)
        ]
    )
    mass.get_provider = MagicMock(return_value=_real_radio_provider(mass))

    result = await plugin._tracks_from_seeds(
        ["library://playlist/seed"], target_size=25, is_dynamic=True
    )

    mass.player_queues.get_tracks_for_playback.assert_awaited_once()
    base_ids = {track.item_id for track in base_tracks}
    assert sum(1 for track in result if track.item_id in base_ids) >= 5
    assert len(result) <= 75


@pytest.mark.asyncio
async def test_tracks_from_seeds_accumulates_batches_for_large_target() -> None:
    """Static: a single ~30-track batch can't fill a target of 100, so batches accumulate."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # a playlist seed is the realistic multi-track case; a track seed resolves to just itself
    seed = _make_mock_track("seed", "library://playlist/seed")
    seed.media_type = MediaType.PLAYLIST
    ctrl = MagicMock()
    ctrl.get = AsyncMock(return_value=seed)
    mass.music.get_controller = MagicMock(return_value=ctrl)

    base_tracks = [_radio_track(f"base_{i}") for i in range(40)]
    mass.player_queues.get_tracks_for_playback = AsyncMock(return_value=base_tracks)
    mass.music.tracks.similar_tracks = AsyncMock(
        side_effect=lambda item_id, _provider, **_kwargs: [
            _radio_track(f"{item_id}_sim_{i}") for i in range(25)
        ]
    )
    mass.get_provider = MagicMock(return_value=_real_radio_provider(mass))

    result = await plugin._tracks_from_seeds(
        ["library://playlist/seed"], target_size=100, is_dynamic=False
    )

    assert mass.player_queues.get_tracks_for_playback.await_count > 1
    assert len(result) >= 100


@pytest.mark.asyncio
async def test_tracks_from_seeds_static_gets_headroom_above_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Static generation accumulates well past target_size, giving post-filters headroom."""
    # the radio provider re-samples base tracks per batch, and each mocked similar-track lookup
    # returns fresh mocks, so a base track drawn twice re-adds ids the provider cannot dedupe;
    # pin the provider's draws so the unique-id count does not depend on entropy
    monkeypatch.setattr("music_assistant.providers.radio_playlist.random", random.Random(1))  # noqa: S311 - test data
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    seed = _make_mock_track("seed", "library://playlist/seed")
    seed.media_type = MediaType.PLAYLIST
    ctrl = MagicMock()
    ctrl.get = AsyncMock(return_value=seed)
    mass.music.get_controller = MagicMock(return_value=ctrl)

    base_tracks = [_radio_track(f"base_{i}") for i in range(40)]
    mass.player_queues.get_tracks_for_playback = AsyncMock(return_value=base_tracks)
    mass.music.tracks.similar_tracks = AsyncMock(
        side_effect=lambda item_id, _provider, **_kwargs: [
            _radio_track(f"{item_id}_sim_{i}") for i in range(25)
        ]
    )
    mass.get_provider = MagicMock(return_value=_real_radio_provider(mass))

    result = await plugin._tracks_from_seeds(
        ["library://playlist/seed"], target_size=100, is_dynamic=False
    )

    assert len({track.item_id for track in result}) > 200


@pytest.mark.asyncio
async def test_tracks_from_seeds_survives_an_unproductive_radio_batch() -> None:
    """A batch that redraws only already-seen base tracks must not end accumulation."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    seed = _make_mock_track("seed", "library://playlist/seed")
    seed.media_type = MediaType.PLAYLIST
    ctrl = MagicMock()
    ctrl.get = AsyncMock(return_value=seed)
    mass.music.get_controller = MagicMock(return_value=ctrl)

    # the second batch redraws the first batch's base tracks, whose few similar tracks the first
    # batch already added in full, so it adds nothing; every later batch draws fresh base tracks
    base_batches = [[_radio_track(f"base_{batch}_{i}") for i in range(5)] for batch in range(20)]
    base_batches.insert(1, base_batches[0])
    mass.player_queues.get_tracks_for_playback = AsyncMock(side_effect=base_batches)
    # a base track always yields the same similar tracks, so redraws dedupe like real Tracks do
    similar_by_base: dict[str, list[MagicMock]] = {}

    def _similar(item_id: str, _provider: str, **_kwargs: Any) -> list[MagicMock]:
        if item_id not in similar_by_base:
            similar_by_base[item_id] = [_radio_track(f"{item_id}_sim_{i}") for i in range(5)]
        return similar_by_base[item_id]

    mass.music.tracks.similar_tracks = AsyncMock(side_effect=_similar)
    mass.get_provider = MagicMock(return_value=_real_radio_provider(mass))

    result = await plugin._tracks_from_seeds(
        ["library://playlist/seed"], target_size=100, is_dynamic=False
    )

    # static generation accumulates up to target_size * 3 so post-filters keep headroom
    assert len({track.item_id for track in result}) == 300


@pytest.mark.asyncio
async def test_tracks_from_seeds_low_yield_batches_keep_accumulating() -> None:
    """Batches yielding few (but new) tracks keep accumulating until the budget is met."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    seed = _make_mock_track("seed", "library://playlist/seed")
    seed.media_type = MediaType.PLAYLIST
    ctrl = MagicMock()
    ctrl.get = AsyncMock(return_value=seed)
    mass.music.get_controller = MagicMock(return_value=ctrl)

    # every batch yields exactly 5 fresh tracks; a round cap sized for ~25-track batches
    # would stop far short of the 150-track static budget (50 * 3)
    counter = iter(range(10_000))
    radio_prov = MagicMock()
    radio_prov.get_dynamic_tracks = AsyncMock(
        side_effect=lambda *_args, **_kwargs: [
            _radio_track(f"track_{next(counter)}") for _ in range(5)
        ]
    )
    mass.get_provider = MagicMock(return_value=radio_prov)

    result = await plugin._tracks_from_seeds(
        ["library://playlist/seed"], target_size=50, is_dynamic=False
    )

    assert len(result) == 150
    assert radio_prov.get_dynamic_tracks.await_count == 30
