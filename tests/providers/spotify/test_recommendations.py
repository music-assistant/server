"""Unit tests for the Spotify provider's Discover (recommendation) rows."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.media_items import Album, BrowseFolder

from music_assistant.providers.spotify.provider import SpotifyProvider
from tests.common import use_real_create_task
from tests.providers.spotify.test_browse import (
    _make_album_obj,
    _make_category_obj,
)


@pytest.fixture
def get_data() -> AsyncMock:
    """Return an AsyncMock standing in for SpotifyProvider._get_data."""
    return AsyncMock()


@pytest.fixture
def provider(get_data: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> SpotifyProvider:
    """Return a SpotifyProvider with mocked mass/cache, bypassing __init__."""
    prov = object.__new__(SpotifyProvider)
    # instance_id and domain are read-only properties backed by config/manifest
    prov.config = MagicMock(instance_id="spotify--test")
    prov.manifest = MagicMock(domain="spotify")
    prov.logger = MagicMock()
    prov._sp_user = None

    mass = MagicMock()
    mass.metadata.locale = "de_DE"
    # bypass the use_cache decorator: always miss
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    use_real_create_task(mass)
    prov.mass = mass

    monkeypatch.setattr(prov, "_get_data", get_data)
    return prov


@pytest.mark.asyncio
async def test_get_recommendations_lists_rows_without_fetching(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """The rows listing returns descriptors only, without any backend call."""
    rows = await provider.get_recommendations()

    get_data.assert_not_awaited()
    assert [row.item_id for row in rows] == [
        "recently_played",
        "recently_played_collections",
        "new_releases",
        "genres_and_moods",
    ]
    # a contributed row stays off by default
    assert all(not row.enabled_by_default for row in rows)
    assert all(not row.items for row in rows)


@pytest.mark.asyncio
async def test_get_recommendation_items_new_releases(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """The new_releases row serves the curated new releases albums."""
    get_data.return_value = {"albums": {"items": [_make_album_obj("a1", "Album 1")]}}

    items = await provider.get_recommendation_items("new_releases")

    get_data.assert_awaited_once_with("browse/new-releases", limit=50, use_global_session=True)
    assert [item.item_id for item in items] == ["a1"]
    assert all(isinstance(item, Album) for item in items)


@pytest.mark.asyncio
async def test_get_recommendation_items_genres_and_moods(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """The genres_and_moods row serves the browse categories as folders."""
    get_data.return_value = {
        "categories": {
            "items": [_make_category_obj("pop", "Pop"), _make_category_obj("rock", "Rock")]
        }
    }

    items = await provider.get_recommendation_items("genres_and_moods")

    get_data.assert_awaited_once_with(
        "browse/categories", locale="de_DE", limit=50, use_global_session=True
    )
    assert len(items) == 2
    assert all(isinstance(item, BrowseFolder) for item in items)
    pop = items[0]
    assert isinstance(pop, BrowseFolder)
    assert pop.name == "Pop"
    assert pop.path == "spotify--test://categories/pop"


@pytest.mark.asyncio
async def test_get_recommendation_items_category_artwork(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """A category with icons carries its artwork on the folder."""
    get_data.return_value = {
        "categories": {
            "items": [
                _make_category_obj(
                    "pop",
                    "Pop",
                    icons=[
                        {"url": "https://i.scdn.co/pop_64.png", "height": 64, "width": 64},
                        {"url": "https://i.scdn.co/pop_640.png", "height": 640, "width": 640},
                    ],
                ),
                _make_category_obj("rock", "Rock"),
            ]
        }
    }

    items = await provider.get_recommendation_items("genres_and_moods")

    pop = items[0]
    assert isinstance(pop, BrowseFolder)
    assert pop.image is not None
    assert pop.image.path == "https://i.scdn.co/pop_640.png"
    rock = items[1]
    assert isinstance(rock, BrowseFolder)
    assert rock.image is None


@pytest.mark.asyncio
async def test_get_recommendation_items_empty_row_is_empty_list(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """A row whose backend section is unavailable resolves to an empty list."""
    get_data.return_value = {}

    assert await provider.get_recommendation_items("new_releases") == []
    assert await provider.get_recommendation_items("genres_and_moods") == []


@pytest.mark.asyncio
async def test_get_recommendation_items_unknown_row_is_empty(provider: SpotifyProvider) -> None:
    """An unknown row id yields an empty list without a backend call."""
    assert await provider.get_recommendation_items("bogus") == []
