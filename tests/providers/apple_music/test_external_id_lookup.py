"""Unit tests for Apple Music external ID lookup."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ExternalID

from music_assistant.mass import MusicAssistant
from music_assistant.providers.apple_music.media import AppleMusicMediaManager
from tests.common import wait_for_cache_writes


def _make_media_manager() -> tuple[AppleMusicMediaManager, MagicMock]:
    """Return a MediaManager together with its mock provider."""
    provider = MagicMock()
    provider.logger = MagicMock()
    provider.storefront = "us"
    provider.instance_id = "apple_music--test"
    provider.domain = "apple_music"

    api_mock = MagicMock()
    api_mock.get_data = AsyncMock()
    api_mock.get_ratings = AsyncMock(return_value={})
    provider.api_client = api_mock  # Changed from provider.api to provider.api_client

    mass = MagicMock()
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    mass.create_task = MagicMock(side_effect=lambda coro, **_: asyncio.create_task(coro))
    provider.mass = mass

    return AppleMusicMediaManager(provider), api_mock


@pytest.fixture
async def cached_media_manager(
    mass_minimal: MusicAssistant,
) -> tuple[AppleMusicMediaManager, MagicMock]:
    """Return a MediaManager backed by a real cache, together with its mock API client."""
    await mass_minimal.cache._setup_database()
    manager, api_mock = _make_media_manager()
    manager.mass = mass_minimal
    return manager, api_mock


@pytest.mark.asyncio
async def test_get_track_by_isrc() -> None:
    """Track lookup by ISRC calls the correct API endpoint."""
    manager, api_mock = _make_media_manager()

    api_mock.get_data.return_value = {
        "data": [
            {
                "id": "1234567890",
                "type": "songs",
                "attributes": {
                    "name": "Test Track",
                    "artistName": "Test Artist",
                    "isrc": "USABC1234567",
                },
            }
        ]
    }

    result = await manager.get_track_by_external_id("US-ABC-12-34567", ExternalID.ISRC)

    assert result is not None
    api_mock.get_data.assert_called_once()
    call_args = api_mock.get_data.call_args
    assert "catalog/us/songs" in call_args[0][0]
    assert call_args[1]["include"] == "artists,albums"
    assert call_args[1]["filter[isrc]"] == "USABC1234567"


@pytest.mark.asyncio
async def test_get_track_by_isrc_not_found() -> None:
    """Track lookup returns None when ISRC is not found."""
    manager, api_mock = _make_media_manager()

    api_mock.get_data.return_value = {"data": []}

    result = await manager.get_track_by_external_id("USZZZ9999999", ExternalID.ISRC)

    assert result is None
    api_mock.get_data.assert_called_once()


@pytest.mark.asyncio
async def test_get_track_by_isrc_not_found_is_cached(
    cached_media_manager: tuple[AppleMusicMediaManager, MagicMock],
) -> None:
    """Track lookup by an ISRC Apple Music does not have asks the API once, then the cache."""
    manager, api_mock = cached_media_manager
    api_mock.get_data.return_value = {"data": []}

    assert await manager.get_track_by_external_id("USZZZ9999999", ExternalID.ISRC) is None
    await wait_for_cache_writes(manager.mass)
    assert await manager.get_track_by_external_id("USZZZ9999999", ExternalID.ISRC) is None

    api_mock.get_data.assert_called_once()


@pytest.mark.asyncio
async def test_get_track_by_wrong_id_type() -> None:
    """Track lookup returns None for unsupported ID types."""
    manager, api_mock = _make_media_manager()

    result = await manager.get_track_by_external_id("123456", ExternalID.BARCODE)

    assert result is None
    api_mock.get_data.assert_not_called()


@pytest.mark.asyncio
async def test_get_track_by_invalid_isrc() -> None:
    """Track lookup does not call the API for an invalid ISRC."""
    manager, api_mock = _make_media_manager()

    result = await manager.get_track_by_external_id("invalid-isrc", ExternalID.ISRC)

    assert result is None
    api_mock.get_data.assert_not_called()


@pytest.mark.asyncio
async def test_get_album_by_upc() -> None:
    """Album lookup by UPC calls the correct API endpoint."""
    manager, api_mock = _make_media_manager()

    api_mock.get_data.return_value = {
        "data": [
            {
                "id": "9876543210",
                "type": "albums",
                "attributes": {
                    "name": "Test Album",
                    "artistName": "Test Artist",
                    "upc": "123456789012",
                },
            }
        ]
    }

    result = await manager.get_album_by_external_id("00123456789012", ExternalID.BARCODE)

    assert result is not None
    api_mock.get_data.assert_called_once()
    call_args = api_mock.get_data.call_args
    assert "catalog/us/albums" in call_args[0][0]
    assert call_args[1]["include"] == "artists"
    assert call_args[1]["filter[upc]"] == "123456789012"


@pytest.mark.asyncio
async def test_get_album_by_barcode() -> None:
    """Album lookup by BARCODE (synonym for UPC) works."""
    manager, api_mock = _make_media_manager()

    api_mock.get_data.return_value = {
        "data": [
            {
                "id": "9876543210",
                "type": "albums",
                "attributes": {
                    "name": "Test Album",
                    "artistName": "Test Artist",
                    "upc": "123456789012",
                },
            }
        ]
    }

    result = await manager.get_album_by_external_id("123456789012", ExternalID.BARCODE)

    assert result is not None


@pytest.mark.asyncio
async def test_get_album_by_upc_not_found_is_cached(
    cached_media_manager: tuple[AppleMusicMediaManager, MagicMock],
) -> None:
    """Album lookup by a UPC Apple Music does not have asks the API once, then the cache."""
    manager, api_mock = cached_media_manager
    api_mock.get_data.return_value = {"data": []}

    assert await manager.get_album_by_external_id("123456789012", ExternalID.BARCODE) is None
    await wait_for_cache_writes(manager.mass)
    assert await manager.get_album_by_external_id("123456789012", ExternalID.BARCODE) is None

    api_mock.get_data.assert_called_once()


@pytest.mark.asyncio
async def test_get_album_by_wrong_id_type() -> None:
    """Album lookup returns None for unsupported ID types."""
    manager, api_mock = _make_media_manager()

    result = await manager.get_album_by_external_id("USTEST1234567", ExternalID.ISRC)

    assert result is None
    api_mock.get_data.assert_not_called()


@pytest.mark.asyncio
async def test_get_album_by_invalid_barcode() -> None:
    """Album lookup does not call the API for an invalid barcode."""
    manager, api_mock = _make_media_manager()

    result = await manager.get_album_by_external_id("invalid-barcode", ExternalID.BARCODE)

    assert result is None
    api_mock.get_data.assert_not_called()
