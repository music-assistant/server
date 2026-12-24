"""Tests for the Qobuz library sync marker."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError

from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.mass import MusicAssistant
from music_assistant.providers.qobuz import SUPPORTED_FEATURES, QobuzProvider
from tests.common import wait_for_cache_writes

FAVORITE_MEDIA_TYPES = [
    (MediaType.ARTIST, "artists"),
    (MediaType.ALBUM, "albums"),
    (MediaType.TRACK, "tracks"),
]


class FakeFavorites:
    """The favourites listing of one media type, newest first, as Qobuz serves it."""

    def __init__(self, favorite_type: str, count: int) -> None:
        """Hold count favourites, the newest with the highest id and date."""
        self.favorite_type = favorite_type
        self.items = [{"id": idx, "favorited_at": 1000 + idx} for idx in range(count, 0, -1)]

    def add(self, item_id: int, favorited_at: int) -> None:
        """Favourite an item."""
        self.items.insert(0, {"id": item_id, "favorited_at": favorited_at})

    def remove(self, item_id: int) -> None:
        """Remove an item from the favourites."""
        self.items = [item for item in self.items if item["id"] != item_id]

    async def get_data(self, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        """Answer a favourites request like the Qobuz API."""
        assert endpoint == "favorite/getUserFavorites"
        assert kwargs["type"] == self.favorite_type
        offset, limit = kwargs["offset"], kwargs["limit"]
        page = self.items[offset : offset + limit]
        return {
            self.favorite_type: {
                "offset": offset,
                "limit": limit,
                "total": len(self.items),
                "items": page,
            }
        }


@pytest.fixture
def provider() -> QobuzProvider:
    """Return a QobuzProvider with mocked dependencies and a logged in user."""
    mass = Mock()
    mass.metadata.locale = "en_US"
    manifest = Mock()
    manifest.domain = "qobuz"
    config = Mock()
    config.instance_id = "qobuz_test"
    config.name = "Qobuz Test"
    config.get_value.side_effect = lambda key, default=None: {"log_level": "GLOBAL"}.get(
        key, default
    )
    provider = QobuzProvider(mass, manifest, config, SUPPORTED_FEATURES)
    provider._user_auth_info = {"user": {"id": 123}, "user_auth_token": "token"}
    return provider


def _with_favorites(provider: QobuzProvider, favorites: FakeFavorites) -> AsyncMock:
    get_data = AsyncMock(side_effect=favorites.get_data)
    provider._get_data = get_data  # type: ignore[method-assign]
    return get_data


@pytest.mark.parametrize(("media_type", "favorite_type"), FAVORITE_MEDIA_TYPES)
async def test_marker_of_newest_favorite(
    provider: QobuzProvider, media_type: MediaType, favorite_type: str
) -> None:
    """The marker holds the total and the newest favourite, from one smallest page request."""
    favorites = FakeFavorites(favorite_type, 3)
    get_data = _with_favorites(provider, favorites)

    assert await provider.get_library_sync_marker(media_type) == "3|3|1003"
    get_data.assert_awaited_once_with(
        "favorite/getUserFavorites", type=favorite_type, limit=1, offset=0
    )


@pytest.mark.parametrize(("media_type", "favorite_type"), FAVORITE_MEDIA_TYPES)
async def test_marker_follows_listing_changes(
    provider: QobuzProvider, mass_minimal: MusicAssistant, media_type: MediaType, favorite_type: str
) -> None:
    """The marker stays equal for an unchanged listing and changes on every edit of it."""
    await mass_minimal.cache._setup_database()
    provider.mass = mass_minimal
    favorites = FakeFavorites(favorite_type, 3)
    _with_favorites(provider, favorites)
    markers: list[str | None] = []

    async def marker() -> str | None:
        result = await provider.get_library_sync_marker(media_type)
        # a marker kept by a cache would hide the next change
        await wait_for_cache_writes(mass_minimal)
        return result

    async def assert_changed() -> None:
        new_marker = await marker()
        assert new_marker not in markers
        markers.append(new_marker)

    await assert_changed()
    assert await marker() == markers[-1]
    favorites.add(10, 2000)
    await assert_changed()
    # an older favourite removed leaves the newest in place
    favorites.remove(2)
    await assert_changed()
    # one removed and another added keeps the total
    favorites.remove(1)
    favorites.add(11, 2001)
    await assert_changed()
    # the newest replaced by another favourite added in the same second
    favorites.remove(11)
    favorites.add(12, 2001)
    await assert_changed()
    # the newest favourite removed and favourited again keeps the total and the id
    favorites.remove(12)
    favorites.add(12, 2002)
    await assert_changed()
    assert markers[-1] == "3|12|2002"


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        {"tracks": None},
        {"tracks": {"items": [{"id": 3, "favorited_at": 1003}]}},
        {"tracks": {"total": 0, "items": []}},
        {"tracks": {"total": 3}},
        {"tracks": {"total": 3, "items": [{"favorited_at": 1003}]}},
    ],
    ids=[
        "no_answer",
        "no_listing",
        "null_listing",
        "no_total",
        "no_favourites",
        "no_items",
        "no_id",
    ],
)
async def test_marker_without_total_or_newest_is_none(
    provider: QobuzProvider, answer: dict[str, Any] | None
) -> None:
    """An answer without the total or an identifiable newest favourite gives no marker."""
    provider._get_data = AsyncMock(return_value=answer)  # type: ignore[method-assign]

    assert await provider.get_library_sync_marker(MediaType.TRACK) is None


async def test_marker_without_favourite_date(provider: QobuzProvider) -> None:
    """A newest favourite without its date still identifies the listing by total and id."""
    answer = {"tracks": {"total": 3, "items": [{"id": 3}]}}
    provider._get_data = AsyncMock(return_value=answer)  # type: ignore[method-assign]

    assert await provider.get_library_sync_marker(MediaType.TRACK) == "3|3|"


async def test_playlists_have_no_marker(provider: QobuzProvider) -> None:
    """Playlists always get a full sync, without a marker request."""
    provider._get_data = AsyncMock()  # type: ignore[method-assign]

    assert await provider.get_library_sync_marker(MediaType.PLAYLIST) is None
    provider._get_data.assert_not_awaited()


async def test_marker_request_error_propagates(provider: QobuzProvider) -> None:
    """A failed marker request raises, which the library sync turns into a full sync."""
    provider._get_data = AsyncMock(side_effect=InvalidDataError("boom"))  # type: ignore[method-assign]

    with pytest.raises(InvalidDataError):
        await provider.get_library_sync_marker(MediaType.TRACK)


async def test_marker_request_takes_one_throttled_request(provider: QobuzProvider) -> None:
    """The marker request takes one slot of the provider's throttler and one uncached GET."""
    throttler = ThrottlerManager(rate_limit=2, period=1)
    provider.throttler = throttler
    response = MagicMock(status=200)
    response.json = AsyncMock(
        return_value={"tracks": {"total": 3, "items": [{"id": 3, "favorited_at": 1003}]}}
    )
    http_get = MagicMock()
    http_get.return_value.__aenter__ = AsyncMock(return_value=response)
    http_get.return_value.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(throttler, "acquire", wraps=throttler.acquire) as acquire,
        patch.object(provider.mass.http_session, "get", http_get),
    ):
        assert await provider.get_library_sync_marker(MediaType.TRACK) == "3|3|1003"
    acquire.assert_called_once()
    http_get.assert_called_once()
    assert http_get.call_args.kwargs["params"] == {"type": "tracks", "limit": 1, "offset": 0}
