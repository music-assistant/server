"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.media_items import (
    ProviderMapping,
    Track,
)

from music_assistant.helpers.track_filter import track_filter
from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    LOGIC_AND,
    LOGIC_OR,
    SmartPlaylistRules,
)
from tests.common import set_music_source_access, use_real_create_task
from tests.providers.smart_playlist.helpers import (
    _make_mock_track,
)


@pytest.mark.asyncio
async def test_dynamic_playlist_applies_recency_filter() -> None:
    """A dynamic smart playlist drops filter-rejected tracks at the boundary."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    rules = SmartPlaylistRules(is_dynamic=True)
    cast("Any", plugin)._resolve_rules_for_playlist_id = AsyncMock(return_value=("42", rules))
    sample = [_make_mock_track("keep"), _make_mock_track("drop")]
    cast("Any", plugin)._cached_dynamic_sample = AsyncMock(return_value=sample)

    with track_filter(lambda track: track.item_id != "drop"):
        result = await plugin.get_playlist_tracks("42")

    assert [track.item_id for track in result] == ["keep"]


@pytest.mark.asyncio
async def test_static_playlist_ignores_recency_filter() -> None:
    """A non-dynamic smart playlist is evaluated as-is and never recency-filtered."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    rules = SmartPlaylistRules(is_dynamic=False)
    cast("Any", plugin)._resolve_rules_for_playlist_id = AsyncMock(return_value=("42", rules))
    evaluated = [_make_mock_track("keep"), _make_mock_track("drop")]
    cast("Any", plugin)._evaluate_rules = AsyncMock(return_value=evaluated)

    with track_filter(lambda track: track.item_id != "drop"):
        result = await plugin.get_playlist_tracks("42")

    assert [track.item_id for track in result] == ["keep", "drop"]


@pytest.mark.parametrize("logic", [LOGIC_AND, LOGIC_OR])
@pytest.mark.parametrize("source", ["library", "genre", "folder", "seed"])
async def test_exclude_favorites_uses_personal_state_for_every_source(
    logic: str, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exclusion vetoes matched likes, keeping dislikes and unrated tracks from every source."""
    mass = MagicMock()
    manifest = MagicMock(domain="smart_playlist")
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    user = User(user_id="user-a", username="a", role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.evaluator.get_current_user", lambda: user
    )
    tracks = [
        Track(
            item_id=str(i),
            provider="library",
            name=f"Track {i}",
            provider_mappings={
                ProviderMapping(
                    item_id=str(i),
                    provider_domain="filesystem_local",
                    provider_instance="filesystem_local--test",
                )
            },
        )
        for i in range(1, 4)
    ]
    tracks[0].favorite = None
    tracks[1].favorite = True
    tracks[2].favorite = True
    mass.music.database.get_rows_from_query = AsyncMock(
        return_value=[
            {"media_type": "track", "item_id": 1, "favorite": 1, "provider_instance": None},
            {"media_type": "track", "item_id": 2, "favorite": 0, "provider_instance": None},
        ]
    )
    library_tracks = AsyncMock(return_value=tracks)
    monkeypatch.setattr(plugin, "_get_library_tracks", library_tracks)
    monkeypatch.setattr(plugin, "_folder_tracks", AsyncMock(return_value=tracks))
    monkeypatch.setattr(plugin, "_tracks_from_seeds", AsyncMock(return_value=tracks))
    rules = SmartPlaylistRules(
        exclude_favorites=True,
        logic=logic,
        genre_ids=[5] if source == "genre" else [],
        folder_paths=["filesystem_local--test://Music"] if source == "folder" else [],
        seed_track_uris=["library://track/10"] if source == "seed" else [],
        limit=10,
    )

    result = await plugin._evaluate_rules(rules)

    assert {track.item_id for track in result} == {"2", "3"}
    assert {track.favorite for track in result} == {False, None}
    if source == "genre":
        library_tracks.assert_awaited_once()
        assert library_tracks.await_args is not None
        assert library_tracks.await_args.kwargs["genre_ids"] == [5]
    mass.music.database.get_rows_from_query.assert_awaited_once()
    assert mass.music.database.get_rows_from_query.await_args.args[1]["user_id"] == "user-a"


async def test_exclude_favorites_resolves_provider_mappings_before_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A liked library mapping vetoes a seed result before the final limit is applied."""
    mass = MagicMock()
    manifest = MagicMock(domain="smart_playlist")
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    user = User(user_id="user-a", username="a", role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.evaluator.get_current_user", lambda: user
    )
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.evaluator.random.shuffle", lambda _: None
    )
    tracks = [
        Track(
            item_id=str(i),
            provider="spotify--test",
            name=f"Track {i}",
            provider_mappings={
                ProviderMapping(
                    item_id=str(i), provider_domain="spotify", provider_instance="spotify--test"
                )
            },
        )
        for i in range(1, 3)
    ]
    mass.music.database.get_rows_from_query = AsyncMock(
        return_value=[
            {
                "media_type": "track",
                "item_id": 100,
                "favorite": 1,
                "provider_instance": "spotify--test",
                "provider_item_id": "1",
            }
        ]
    )
    monkeypatch.setattr(plugin, "_tracks_from_seeds", AsyncMock(return_value=tracks))
    rules = SmartPlaylistRules(
        seed_track_uris=["spotify--test://track/seed"], exclude_favorites=True, limit=1
    )

    assert [track.item_id for track in await plugin._evaluate_rules(rules)] == ["2"]


async def test_exclude_favorites_dynamic_cache_rechecks_likes_and_keys_on_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cached tracks use personal keys and newly liked tracks cannot survive the return boundary."""
    mass = MagicMock()
    manifest = MagicMock(domain="smart_playlist")
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    rules = SmartPlaylistRules(exclude_favorites=True)
    monkeypatch.setattr(
        plugin, "_resolve_rules_for_playlist_id", AsyncMock(return_value=("42", rules))
    )
    track = Track(item_id="1", provider="library", name="Cached", provider_mappings=set())
    sample_mock = AsyncMock(return_value=[track])
    monkeypatch.setattr(plugin, "_cached_dynamic_sample", sample_mock)
    current_user = User(user_id="user-a", username="a", role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user", lambda: current_user
    )
    set_music_source_access(mass, {})
    rows_mock = AsyncMock(return_value=[])
    mass.music.database.get_rows_from_query = rows_mock

    assert await plugin.get_playlist_tracks("42") == [track]
    rows_mock.return_value = [
        {"media_type": "track", "item_id": 1, "favorite": 1, "provider_instance": None}
    ]
    with track_filter(lambda _: False):
        assert await plugin.get_playlist_tracks("42") == []
    current_user = User(user_id="user-b", username="b", role=UserRole.USER)
    rows_mock.return_value = []
    assert await plugin.get_playlist_tracks("42") == [track]
    assert [call.kwargs["favorites_user_id"] for call in sample_mock.await_args_list] == [
        "user-a",
        "user-a",
        "user-b",
    ]


async def test_exclude_favorites_count_and_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count and preview apply the same favorite exclusion as playback."""
    mass = MagicMock()
    manifest = MagicMock(domain="smart_playlist")
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    user = User(user_id="user-a", username="a", role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.evaluator.get_current_user", lambda: user
    )
    tracks = [
        Track(
            item_id=str(i),
            provider="library",
            name=f"Track {i}",
            provider_mappings={
                ProviderMapping(
                    item_id=str(i),
                    provider_domain="filesystem_local",
                    provider_instance="filesystem_local--test",
                )
            },
            duration=60,
        )
        for i in range(1, 3)
    ]
    monkeypatch.setattr(plugin, "_get_library_tracks", AsyncMock(return_value=tracks))
    mass.music.database.get_rows_from_query = AsyncMock(
        return_value=[
            {"media_type": "track", "item_id": 1, "favorite": 1, "provider_instance": None}
        ]
    )

    assert await plugin.count_tracks({"exclude_favorites": True}) == {
        "count": 1,
        "duration_seconds": 60,
    }
    assert [
        track["item_id"] for track in await plugin.preview_tracks({"exclude_favorites": True})
    ] == ["2"]


async def test_exclude_favorites_cache_evaluation_restores_user(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sessionless cache refresh evaluates exclusion using the user from its cache key."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    use_real_create_task(mass)
    manifest = MagicMock(domain="smart_playlist")
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()
    plugin._rules_store["42"] = SmartPlaylistRules(exclude_favorites=True)
    user = User(user_id="user-a", username="a", role=UserRole.USER)
    mass.webserver.auth.get_user = AsyncMock(return_value=user)
    track = Track(
        item_id="1",
        provider="library",
        name="Liked",
        provider_mappings={
            ProviderMapping(
                item_id="1",
                provider_domain="filesystem_local",
                provider_instance="filesystem_local--test",
            )
        },
    )
    monkeypatch.setattr(plugin, "_get_library_tracks", AsyncMock(return_value=[track]))
    mass.music.database.get_rows_from_query = AsyncMock(
        return_value=[
            {"media_type": "track", "item_id": 1, "favorite": 1, "provider_instance": None}
        ]
    )

    result = await asyncio.create_task(
        plugin._cached_dynamic_sample("42", ("filesystem_local--test",), favorites_user_id="user-a")
    )

    assert result == []
    mass.webserver.auth.get_user.assert_awaited_once_with("user-a")
    assert mass.music.database.get_rows_from_query.await_args.args[1]["user_id"] == "user-a"
