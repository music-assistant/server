"""Test reading MusicMe playlists."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from music_assistant.providers.musicme.provider import MusicMeProvider
from tests.common import use_real_create_task

PLAYLIST_DATA = {
    "item": {"id": "12345", "name": "Ma playlist"},
    "results": {"tracks": [{"barcode": "0196874631928-01_01", "title": "Pas sage"}]},
}


@pytest.fixture(autouse=True)
def uncached(provider: MusicMeProvider) -> None:
    """Make the @use_cache decorator treat every call as a cache miss."""
    provider.mass.cache.get_with_freshness = AsyncMock(  # type: ignore[method-assign]
        return_value=(None, False, False)
    )
    provider.mass.cache.set = AsyncMock()  # type: ignore[method-assign]
    use_real_create_task(provider.mass)


@pytest.mark.parametrize("playlist_id", ["pl-12345", "12345"])
async def test_playlist_tracks_are_read_by_the_numeric_id(
    provider: MusicMeProvider, playlist_id: str
) -> None:
    """Test that the tracks of a playlist of a library account, whose id has a prefix, are read."""
    provider._api_get = AsyncMock(return_value=PLAYLIST_DATA)  # type: ignore[method-assign]

    tracks = await provider.get_playlist_tracks(playlist_id)

    provider._api_get.assert_awaited_once_with("/playlist/12345?resources=tracks")
    assert [track.item_id for track in tracks] == ["0196874631928-01_01"]


@pytest.mark.parametrize("playlist_id", ["pl-12345", "12345"])
async def test_playlist_keeps_the_id_it_was_asked_for(
    provider: MusicMeProvider, playlist_id: str
) -> None:
    """Test that a playlist keeps its id, so the library does not get a second copy of it."""
    provider._api_get = AsyncMock(return_value=PLAYLIST_DATA)  # type: ignore[method-assign]

    playlist = await provider.get_playlist(playlist_id)

    provider._api_get.assert_awaited_once_with("/playlist/12345?resources=tracks")
    assert playlist.item_id == playlist_id
    assert [mapping.item_id for mapping in playlist.provider_mappings] == [playlist_id]
    assert playlist.name == "Ma playlist"
