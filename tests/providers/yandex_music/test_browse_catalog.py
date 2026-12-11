"""Music Catalog: Chart and New Releases browse handlers."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import ProviderFeature

from music_assistant.providers.yandex_music.browse import _BrowseRouter
from music_assistant.providers.yandex_music.provider import YandexMusicProvider

INSTANCE = "yandex_music_instance"


def _provider() -> Mock:
    """Build a provider stub with the real catalog browse handlers bound."""
    provider = Mock(spec=YandexMusicProvider)
    provider.instance_id = INSTANCE
    provider.supported_features = {ProviderFeature.BROWSE}
    provider._browse_chart = YandexMusicProvider._browse_chart.__get__(provider)
    provider._browse_new_releases = YandexMusicProvider._browse_new_releases.__get__(provider)
    provider._browse_router = _BrowseRouter(provider)
    return provider


@pytest.mark.asyncio
async def test_chart_returns_the_recommendation_tracks() -> None:
    """Chart browse returns the tracks built for the Discover row."""
    provider = _provider()
    track = Mock()
    provider._get_chart_recommendations = AsyncMock(return_value=Mock(items=[track]))

    items = await YandexMusicProvider.browse(provider, f"{INSTANCE}://catalog/chart")

    assert items == [track]
    provider._get_chart_recommendations.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_releases_return_the_recommendation_albums() -> None:
    """New Releases browse returns the albums built for the Discover row."""
    provider = _provider()
    album = Mock()
    provider._get_new_releases_recommendations = AsyncMock(return_value=Mock(items=[album]))

    items = await YandexMusicProvider.browse(provider, f"{INSTANCE}://catalog/new_releases")

    assert items == [album]
    provider._get_new_releases_recommendations.assert_awaited_once()


@pytest.mark.asyncio
async def test_catalog_rows_are_empty_when_the_api_has_nothing() -> None:
    """A failed or empty recommendation builder yields an empty folder, not a crash."""
    provider = _provider()
    provider._get_chart_recommendations = AsyncMock(return_value=None)
    provider._get_new_releases_recommendations = AsyncMock(return_value=None)

    assert await YandexMusicProvider.browse(provider, f"{INSTANCE}://catalog/chart") == []
    assert await YandexMusicProvider.browse(provider, f"{INSTANCE}://catalog/new_releases") == []


@pytest.mark.asyncio
async def test_chart_folder_can_be_played_by_item_id() -> None:
    """Playing the folder by its item id resolves the chart tracks, not the library."""
    provider = _provider()
    track = Mock()
    provider._get_chart_recommendations = AsyncMock(return_value=Mock(items=[track]))

    assert await YandexMusicProvider.browse(provider, f"{INSTANCE}://chart") == [track]
    assert await YandexMusicProvider.browse(provider, f"{INSTANCE}://chart/next") == []
