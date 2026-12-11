"""Browse hubs: root composition and hub contents."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import ProviderFeature
from music_assistant_models.media_items import BrowseFolder

from music_assistant.providers.yandex_music.browse import _BrowseRouter
from music_assistant.providers.yandex_music.provider import YandexMusicProvider


def _browse_provider(supported: set[ProviderFeature] | None = None) -> Mock:
    """Build a provider stub that only exercises browse routing."""
    provider = Mock(spec=YandexMusicProvider)
    provider.instance_id = "yandex_music_instance"
    provider.supported_features = supported or {
        ProviderFeature.BROWSE,
        ProviderFeature.LIBRARY_ARTISTS,
        ProviderFeature.LIBRARY_ALBUMS,
        ProviderFeature.LIBRARY_TRACKS,
        ProviderFeature.LIBRARY_PLAYLISTS,
    }
    provider._get_user_wave_presets.return_value = []
    provider._browse_router = _BrowseRouter(provider)
    return provider


@pytest.mark.asyncio
async def test_root_exposes_two_hubs_and_library_folders() -> None:
    """The root is two hubs plus Collection, Pinned and Listening History."""
    provider = _browse_provider()

    items = await YandexMusicProvider.browse(provider, "yandex_music_instance://")

    assert [item.item_id for item in items] == [
        "my_waves_hub",
        "catalog",
        "collection",
        "pinned",
        "history",
    ]
    assert all(isinstance(item, BrowseFolder) for item in items)
    assert [item.name for item in items] == [
        "My Waves",
        "Music Catalog",
        "Collection",
        "Pinned",
        "Listening History",
    ]
    folders = [cast("BrowseFolder", item) for item in items]
    assert [item.path for item in folders] == [
        "yandex_music_instance://my_waves_hub",
        "yandex_music_instance://catalog",
        "yandex_music_instance://collection",
        "yandex_music_instance://pinned",
        "yandex_music_instance://history",
    ]
    assert all(item.is_playable is False for item in items)


@pytest.mark.asyncio
async def test_root_omits_collection_without_library_features() -> None:
    """A provider without library features still shows the hubs and personal folders."""
    provider = _browse_provider({ProviderFeature.BROWSE})

    items = await YandexMusicProvider.browse(provider, "yandex_music_instance://")

    assert [item.item_id for item in items] == [
        "my_waves_hub",
        "catalog",
        "pinned",
        "history",
    ]


@pytest.mark.asyncio
async def test_my_waves_hub_lists_playlist_personal_modes_and_presets() -> None:
    """My Waves starts with the dynamic playlist, then the personal and preset folders."""
    provider = _browse_provider()
    my_wave = Mock()
    my_wave.is_dynamic = True
    provider.get_playlist = AsyncMock(return_value=my_wave)
    provider._get_user_wave_presets.return_value = [{"name": "Calm"}]

    items = await YandexMusicProvider.browse(provider, "yandex_music_instance://my_waves_hub")

    assert items[0] is my_wave
    assert my_wave.is_dynamic is True
    provider.get_playlist.assert_awaited_once()
    assert [item.item_id for item in items[1:]] == [
        "my_waves",
        "my_wave_modes",
        "my_wave_presets",
    ]
    assert [item.name for item in items[1:]] == [
        "Personal Waves",
        "Wave Modes",
        "My Presets",
    ]
    children = [cast("BrowseFolder", item) for item in items[1:]]
    assert [item.path for item in children] == [
        "yandex_music_instance://my_waves_hub/personal",
        "yandex_music_instance://my_waves_hub/modes",
        "yandex_music_instance://my_waves_hub/presets",
    ]


@pytest.mark.asyncio
async def test_my_waves_hub_hides_presets_when_empty() -> None:
    """Saved presets are not advertised when the account has none."""
    provider = _browse_provider()
    my_wave = Mock()
    provider.get_playlist = AsyncMock(return_value=my_wave)

    items = await YandexMusicProvider.browse(provider, "yandex_music_instance://my_waves_hub")

    assert [item.item_id for item in items[1:]] == ["my_waves", "my_wave_modes"]


@pytest.mark.asyncio
async def test_catalog_lists_editorial_rows_then_stations() -> None:
    """Music Catalog orders Chart/New Releases before the curated and full station rows."""
    provider = _browse_provider()

    items = await YandexMusicProvider.browse(provider, "yandex_music_instance://catalog")

    assert [item.item_id for item in items] == [
        "chart",
        "new_releases",
        "picks",
        "mixes",
        "waves_landing",
        "my_waves_set",
        "radio",
    ]
    assert [item.name for item in items] == [
        "Chart",
        "New Releases",
        "Picks",
        "Mixes",
        "Featured Waves",
        "AI Wave Sets",
        "Radio Stations",
    ]
    folders = [cast("BrowseFolder", item) for item in items]
    assert [item.path for item in folders] == [
        "yandex_music_instance://catalog/chart",
        "yandex_music_instance://catalog/new_releases",
        "yandex_music_instance://catalog/picks",
        "yandex_music_instance://catalog/mixes",
        "yandex_music_instance://catalog/featured_waves",
        "yandex_music_instance://catalog/ai_sets",
        "yandex_music_instance://catalog/radio",
    ]
    assert items[0].is_playable is True
    assert all(item.is_playable is False for item in items[1:])
