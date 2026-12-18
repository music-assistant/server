"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    ImageType,
    ProviderSharing,
)
from music_assistant_models.media_items import (
    MediaItemImage,
    Track,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import DYNAMIC_PLAYLIST_SAMPLE_SIZE
from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    SmartPlaylistRules,
)
from tests.common import set_music_source_access, use_real_create_task
from tests.providers.smart_playlist.helpers import (
    _make_mock_track,
)


def _swallow_task(coro: Any, **_: Any) -> None:
    """Close coroutines passed to a mocked mass.create_task so pytest stays quiet."""
    coro.close()


@pytest.mark.asyncio
async def test_get_playlist_tracks_dynamic_cold_evaluates_and_caches(tmp_path: Any) -> None:
    """On a fully-cold cache the sample is evaluated and a store task is scheduled."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    use_real_create_task(mass)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    tracks = [_make_mock_track(str(i), f"library://track/{i}") for i in range(50)]
    library_mock = AsyncMock(return_value=tracks)
    cast("Any", plugin)._get_library_tracks = library_mock

    rules = SmartPlaylistRules(limit=100, is_dynamic=True)
    plugin._rules_store["abc"] = rules

    result = await plugin.get_playlist_tracks("abc")
    assert len(result) <= DYNAMIC_PLAYLIST_SAMPLE_SIZE
    assert len(result) > 5
    # Observable behaviour: the wrapped evaluator ran and its result was stored.
    library_mock.assert_awaited()
    mass.cache.set.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_playlist_tracks_dynamic_returns_fresh_cache(tmp_path: Any) -> None:
    """A fresh cache hit short-circuits evaluation and does not touch the stale path."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    cached = [_make_mock_track(str(i), f"library://track/cached-{i}") for i in range(3)]
    mass.cache.get_with_freshness = AsyncMock(return_value=(cached, True, True))
    mass.cache.set = AsyncMock()
    mass.create_task = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    evaluate_mock = AsyncMock(return_value=[])
    cast("Any", plugin)._evaluate_rules = evaluate_mock

    plugin._rules_store["abc"] = SmartPlaylistRules(limit=100, is_dynamic=True)
    result = await plugin.get_playlist_tracks("abc")
    assert result == cached
    evaluate_mock.assert_not_awaited()
    # A single freshness lookup runs; no scheduled refresh.
    mass.cache.get_with_freshness.assert_awaited_once()
    mass.create_task.assert_not_called()


@pytest.mark.asyncio
async def test_get_playlist_tracks_dynamic_serves_stale_and_refreshes(tmp_path: Any) -> None:
    """A stale-only cache hit is returned immediately and refresh is scheduled."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    stale = [_make_mock_track(str(i), f"library://track/stale-{i}") for i in range(3)]
    # The single freshness lookup returns the expired entry (a stale hit).
    mass.cache.get_with_freshness = AsyncMock(return_value=(stale, False, True))
    mass.cache.set = AsyncMock()
    mass.create_task = MagicMock(side_effect=_swallow_task)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    evaluate_mock = AsyncMock(return_value=[])
    cast("Any", plugin)._evaluate_rules = evaluate_mock

    plugin._rules_store["abc"] = SmartPlaylistRules(limit=100, is_dynamic=True)
    result = await plugin.get_playlist_tracks("abc")
    assert result == stale
    # Synchronous evaluation is skipped — the caller gets the stale sample immediately.
    evaluate_mock.assert_not_awaited()
    # A background refresh is scheduled (task_id keeps it deduped across concurrent calls).
    mass.create_task.assert_called_once()
    task_id = mass.create_task.call_args.kwargs.get("task_id")
    assert task_id
    assert "abc" in task_id


@pytest.mark.asyncio
async def test_get_playlist_tracks_static_uses_full_limit(tmp_path: Any) -> None:
    """get_playlist_tracks uses full rules.limit for static (non-dynamic) playlists."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    tracks = [_make_mock_track(str(i), f"library://track/{i}") for i in range(50)]
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=tracks)

    rules = SmartPlaylistRules(limit=20, is_dynamic=False)
    plugin._rules_store["xyz"] = rules

    result = await plugin.get_playlist_tracks("xyz")
    assert len(result) <= 20
    assert len(result) > 5  # proves limit was not capped at 5


@pytest.mark.asyncio
async def test_get_playlist_resolves_library_id_to_provider_uuid(tmp_path: Any) -> None:
    """get_playlist resolves a library id input to the stored provider UUID."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    plugin._rules_store["abc"] = SmartPlaylistRules(limit=10, is_dynamic=True)

    mapping = MagicMock()
    mapping.provider_instance = plugin.instance_id
    mapping.item_id = "abc"
    library_item = MagicMock()
    library_item.provider_mappings = [mapping]
    # Mock get_library_item for resolving "123" -> "abc"
    mass.music.playlists.get_library_item = AsyncMock(return_value=library_item)
    # Mock get_library_item_by_prov_id to return None (no artwork)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=None)

    playlist = await plugin.get_playlist("123")
    assert playlist.item_id == "abc"


@pytest.mark.asyncio
async def test_get_playlist_loads_library_artwork(
    tmp_path: Any,
) -> None:
    """get_playlist loads artwork from the library when available."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    plugin._rules_store["abc"] = SmartPlaylistRules(limit=10, is_dynamic=False)

    # Mock library item with artwork
    library_artwork = MediaItemImage(
        type=ImageType.THUMB,
        path="generated_artwork.jpg",
        provider="playlist_art",
        remotely_accessible=False,
    )
    library_playlist = MagicMock()
    library_playlist.metadata.images = UniqueList([library_artwork])

    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=library_playlist)

    playlist = await plugin.get_playlist("abc")
    assert playlist.metadata.images is not None
    assert len(playlist.metadata.images) == 1
    assert playlist.metadata.images[0].path == "generated_artwork.jpg"
    assert playlist.metadata.images[0].provider == "playlist_art"

    # Verify library lookup was called
    mass.music.playlists.get_library_item_by_prov_id.assert_awaited_once_with(
        "abc", plugin.instance_id
    )


@pytest.mark.asyncio
async def test_get_playlist_tracks_dynamic_uses_resolved_provider_id(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dynamic track fetch uses resolved provider UUID for the cached sample lookup."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    plugin._rules_store["abc"] = SmartPlaylistRules(limit=100, is_dynamic=True)

    mapping = MagicMock()
    mapping.provider_instance = plugin.instance_id
    mapping.item_id = "abc"
    library_item = MagicMock()
    library_item.provider_mappings = [mapping]
    # Mock get_library_item for resolving "123" -> "abc"
    mass.music.playlists.get_library_item = AsyncMock(return_value=library_item)
    # Mock get_library_item_by_prov_id to return None (no artwork)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=None)

    expected = [_make_mock_track("1", "library://track/1")]
    cached_dynamic_sample_mock = AsyncMock(return_value=expected)
    monkeypatch.setattr(plugin, "_cached_dynamic_sample", cached_dynamic_sample_mock)

    result = await plugin.get_playlist_tracks("123")

    assert result == expected
    cached_dynamic_sample_mock.assert_awaited_once_with("abc", ())


@pytest.mark.asyncio
async def test_get_playlist_tracks_favorites_only_sample_is_keyed_on_the_user(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A favorites-only dynamic sample is the asking user's own, so its cache key names them."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()
    plugin._rules_store["abc"] = SmartPlaylistRules(limit=100, is_dynamic=True, favorites_only=True)
    cached_dynamic_sample_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(plugin, "_cached_dynamic_sample", cached_dynamic_sample_mock)
    set_music_source_access(mass, {})
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user",
        lambda: User(user_id="user-a", username="a", role=UserRole.USER),
    )

    await plugin.get_playlist_tracks("abc", 0)

    cached_dynamic_sample_mock.assert_awaited_once_with("abc", (), favorites_user_id="user-a")


async def test_get_playlist_tracks_serves_a_cached_sample_with_the_asking_users_state(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The favorite state whoever filled a cached sample left on its tracks is not served on."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()
    plugin._rules_store["abc"] = SmartPlaylistRules(limit=100, is_dynamic=True)
    cached = Track(item_id="1", provider="library", name="Cached", provider_mappings=set())
    cached.favorite = True
    monkeypatch.setattr(plugin, "_cached_dynamic_sample", AsyncMock(return_value=[cached]))
    set_music_source_access(mass, {})
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user", lambda: None
    )

    result = await plugin.get_playlist_tracks("abc", 0)

    assert [track.favorite for track in result] == [None]


async def test_get_playlist_tracks_dynamic_cache_key_differs_by_music_sources(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Different sets of music sources produce different cache keys for dynamic playlists."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    plugin._rules_store["abc"] = SmartPlaylistRules(limit=100, is_dynamic=True)

    cached_dynamic_sample_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(plugin, "_cached_dynamic_sample", cached_dynamic_sample_mock)

    set_music_source_access(
        mass,
        {
            "spotify_instance_id": ProviderAccess(owner="user-a", sharing=ProviderSharing.PRIVATE),
            "tidal_instance_id": ProviderAccess(owner="user-a", sharing=ProviderSharing.PRIVATE),
            "qobuz_instance_id": ProviderAccess(owner="user-b", sharing=ProviderSharing.PRIVATE),
        },
    )

    # Call once with no user (no restriction)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user", lambda: None
    )
    await plugin.get_playlist_tracks("abc")

    # Call again with a user that only owns two of the three music sources
    restricted_user = User(user_id="user-a", username="user-a", role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user",
        lambda: restricted_user,
    )
    await plugin.get_playlist_tracks("abc")

    calls = cached_dynamic_sample_mock.await_args_list
    assert len(calls) == 2
    # The second argument (user_provider_filter) must differ between the two calls.
    assert calls[0].args[1] != calls[1].args[1]
    assert calls[0].args[1] == ()
    assert calls[1].args[1] == ("spotify_instance_id", "tidal_instance_id")

    # a user who sees no source at all gets nothing, not the unrestricted sample
    no_source_user = User(user_id="user-c", username="user-c", role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user",
        lambda: no_source_user,
    )
    assert await plugin.get_playlist_tracks("abc") == []
    assert len(cached_dynamic_sample_mock.await_args_list) == 2
