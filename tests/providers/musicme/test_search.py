"""Test searching MusicMe and playing what the search finds."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError

from music_assistant.providers.musicme.provider import MusicMeProvider
from tests.common import use_real_create_task

TRACK_ID = "0196874631928-01_01"
SEARCH_DATA = {
    "results": {"tracks": [{"barcode": TRACK_ID, "title": "Pas sage", "streamable": 0}]},
}


def _album_data(streamable: int) -> dict[str, Any]:
    """Return the album response that holds the searched track."""
    track = {"barcode": TRACK_ID, "title": "Pas sage", "streamable": streamable}
    return {"item": {"barcode": "0196874631928"}, "results": {"tracks": [track]}}


@pytest.fixture(autouse=True)
def uncached(provider: MusicMeProvider) -> None:
    """Make the @use_cache decorator treat every call as a cache miss."""
    provider.mass.cache.get_with_freshness = AsyncMock(  # type: ignore[method-assign]
        return_value=(None, False, False)
    )
    provider.mass.cache.set = AsyncMock()  # type: ignore[method-assign]
    use_real_create_task(provider.mass)


async def test_search_returns_tracks(provider: MusicMeProvider) -> None:
    """Test that tracks are found although the search reports them all as not streamable."""
    provider._api_get = AsyncMock(return_value=SEARCH_DATA)  # type: ignore[method-assign]

    result = await provider.search("pas sage", [MediaType.TRACK])

    assert [track.item_id for track in result.tracks] == [TRACK_ID]
    assert result.tracks[0].available


async def test_streamable_track_plays(provider: MusicMeProvider) -> None:
    """Test that a track the album lists as streamable gets a stream url."""
    provider._api_get = AsyncMock(return_value=_album_data(streamable=2))  # type: ignore[method-assign]
    provider._get_stream_url = AsyncMock(return_value="https://stream/1.mp4")  # type: ignore[method-assign]

    details = await provider.get_stream_details(TRACK_ID, MediaType.TRACK)

    assert details.path == "https://stream/1.mp4"


@pytest.mark.parametrize("streamable", [0, 1])
async def test_track_outside_the_subscription_is_refused(
    provider: MusicMeProvider, streamable: int
) -> None:
    """Test that no stream is requested for a track MusicMe only offers as a sample or not at all."""
    provider._api_get = AsyncMock(return_value=_album_data(streamable))  # type: ignore[method-assign]
    provider._get_stream_url = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(MediaNotFoundError, match="Pas sage"):
        await provider.get_stream_details(TRACK_ID, MediaType.TRACK)

    provider._get_stream_url.assert_not_called()


async def test_playing_a_listed_album_fetches_it_once(provider: MusicMeProvider) -> None:
    """Test that the check before playing reads the album listing the cache already holds."""
    cached: dict[str, Any] = {}
    provider.mass.cache.get_with_freshness = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda key, **_: (cached.get(key), key in cached, key in cached)
    )
    provider.mass.cache.set = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda key, data, **_: cached.update({key: data})
    )
    provider._api_get = AsyncMock(return_value=_album_data(streamable=2))  # type: ignore[method-assign]
    provider._get_stream_url = AsyncMock(return_value="https://stream/1.mp4")  # type: ignore[method-assign]

    await provider.get_album_tracks("0196874631928")
    await asyncio.sleep(0)
    await provider.get_stream_details(TRACK_ID, MediaType.TRACK)

    provider._api_get.assert_awaited_once()


async def test_track_missing_from_its_album_is_not_found(provider: MusicMeProvider) -> None:
    """Test that a track its album does not list is reported as not found."""
    provider._api_get = AsyncMock(return_value=_album_data(streamable=2))  # type: ignore[method-assign]

    with pytest.raises(MediaNotFoundError, match="not found"):
        await provider.get_track("0196874631928-01_02")


@pytest.mark.parametrize("results", [[], None, {"tracks": None}])
async def test_album_without_a_track_list_is_not_found(
    provider: MusicMeProvider, results: Any
) -> None:
    """Test that playing a track fails cleanly when its album comes without a track list."""
    provider._api_get = AsyncMock(return_value={"results": results})  # type: ignore[method-assign]

    with pytest.raises(MediaNotFoundError, match="not found"):
        await provider.get_stream_details(TRACK_ID, MediaType.TRACK)


async def test_unusable_album_response_is_not_cached(provider: MusicMeProvider) -> None:
    """Test that a track plays once MusicMe answers properly again after a bad response."""
    cached: dict[str, Any] = {}
    provider.mass.cache.get_with_freshness = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda key, **_: (cached.get(key), key in cached, key in cached)
    )
    provider.mass.cache.set = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda key, data, **_: cached.update({key: data})
    )
    provider._get_stream_url = AsyncMock(return_value="https://stream/1.mp4")  # type: ignore[method-assign]

    provider._api_get = AsyncMock(return_value=None)  # type: ignore[method-assign]
    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details(TRACK_ID, MediaType.TRACK)
    await asyncio.sleep(0)

    provider._api_get = AsyncMock(return_value=_album_data(streamable=2))  # type: ignore[method-assign]
    details = await provider.get_stream_details(TRACK_ID, MediaType.TRACK)

    assert details.path == "https://stream/1.mp4"
