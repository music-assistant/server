"""Browse hubs: new paths delegate to legacy handlers and rewrite child paths."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import ProviderFeature
from music_assistant_models.media_items import BrowseFolder

from music_assistant.providers.yandex_music.browse import _BrowseRouter
from music_assistant.providers.yandex_music.provider import YandexMusicProvider

INSTANCE = "yandex_music_instance"


def _provider() -> Mock:
    """Build a provider stub with only browse routing wired up."""
    provider = Mock(spec=YandexMusicProvider)
    provider.instance_id = INSTANCE
    provider.supported_features = {ProviderFeature.BROWSE}
    provider._get_user_wave_presets.return_value = [{"name": "Calm"}]
    provider._browse_router = _BrowseRouter(provider)
    return provider


def _folder(path: str, item_id: str = "folder") -> BrowseFolder:
    """Build a browse folder as a legacy handler would return it."""
    return BrowseFolder(
        item_id=item_id,
        provider=INSTANCE,
        path=f"{INSTANCE}://{path}",
        name=item_id.title(),
        is_playable=False,
    )


@pytest.mark.asyncio
async def test_catalog_picks_maps_to_legacy_and_rewrites_children() -> None:
    """A new catalog path calls the old picks handler and returns new-tree paths."""
    provider = _provider()
    provider._browse_picks = AsyncMock(return_value=[_folder("picks/mood", "mood")])

    items = await YandexMusicProvider.browse(provider, f"{INSTANCE}://catalog/picks")

    provider._browse_picks.assert_awaited_once_with(f"{INSTANCE}://picks", ["picks"])
    assert isinstance(items[0], BrowseFolder)
    assert items[0].path == f"{INSTANCE}://catalog/picks/mood"


@pytest.mark.asyncio
async def test_catalog_deep_path_keeps_pagination_inside_new_tree() -> None:
    """A deep path keeps the suffix and rewrites the Load more folder too."""
    provider = _provider()
    provider._browse_waves = AsyncMock(return_value=[_folder("radio/genre:rock/next/next", "next")])

    items = await YandexMusicProvider.browse(
        provider, f"{INSTANCE}://catalog/radio/genre:rock/next"
    )

    provider._browse_waves.assert_awaited_once_with(
        f"{INSTANCE}://radio/genre:rock/next", ["radio", "genre:rock", "next"]
    )
    assert isinstance(items[0], BrowseFolder)
    assert items[0].path == f"{INSTANCE}://catalog/radio/genre:rock/next/next"


@pytest.mark.parametrize(
    ("new_path", "handler", "legacy_path"),
    [
        ("catalog/mixes/summer", "_browse_mixes", "mixes/summer"),
        (
            "catalog/featured_waves/custom",
            "_browse_waves_landing",
            "waves_landing/custom",
        ),
        ("catalog/ai_sets/custom", "_browse_vibe_sets", "my_waves_set/custom"),
        ("catalog/radio/genre", "_browse_waves", "radio/genre"),
        ("my_waves_hub/personal", "_browse_waves", "radio/my_waves"),
        ("my_waves_hub/modes", "_browse_my_wave_modes_list", "my_wave_modes"),
        ("my_waves_hub/presets", "_browse_user_presets_list", "my_wave_presets"),
    ],
)
async def test_hub_prefixes_delegate_to_legacy_handlers(
    new_path: str, handler: str, legacy_path: str
) -> None:
    """Every hub prefix maps to its existing handler without changing the suffix."""
    provider = _provider()
    result = _folder(f"{legacy_path}/child", "child")
    if handler in {"_browse_my_wave_modes_list", "_browse_user_presets_list"}:
        setattr(provider, handler, Mock(return_value=[result]))
    else:
        setattr(provider, handler, AsyncMock(return_value=[result]))

    items = await YandexMusicProvider.browse(provider, f"{INSTANCE}://{new_path}")

    assert isinstance(items[0], BrowseFolder)
    assert items[0].path == f"{INSTANCE}://{new_path}/child"


@pytest.mark.asyncio
async def test_legacy_paths_keep_their_own_child_paths() -> None:
    """A legacy bookmark still returns legacy paths, never the new tree."""
    provider = _provider()
    provider._browse_picks = AsyncMock(return_value=[_folder("picks/mood", "mood")])

    items = await YandexMusicProvider.browse(provider, f"{INSTANCE}://picks")

    assert isinstance(items[0], BrowseFolder)
    assert items[0].path == f"{INSTANCE}://picks/mood"


@pytest.mark.asyncio
async def test_catalog_radio_root_excludes_personal_and_featured() -> None:
    """Radio Stations is the full category catalog, not a copy of the other hubs."""
    provider = _provider()
    provider._browse_waves = AsyncMock(
        return_value=[
            _folder("radio/my_waves", "my_waves"),
            _folder("radio/waves_landing", "waves_landing"),
            _folder("radio/genre", "genre"),
        ]
    )

    items = await YandexMusicProvider.browse(provider, f"{INSTANCE}://catalog/radio")

    assert [item.item_id for item in items] == ["genre"]
    assert isinstance(items[0], BrowseFolder)
    assert items[0].path == f"{INSTANCE}://catalog/radio/genre"
