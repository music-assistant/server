"""Tests for removing songs from the Spotify library."""

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ResourceTemporarilyUnavailable

from music_assistant.controllers.cache import CacheController
from music_assistant.providers.spotify.provider import SpotifyProvider

# liked songs that are unavailable in the account's country, and the copy Spotify lists instead
ORIGINAL_ID = "original"
OTHER_ORIGINAL_ID = "other-original"
COPY_ID = "playable-copy"


@pytest.fixture
async def provider(tmp_path: Path) -> AsyncGenerator[SpotifyProvider]:
    """Return a provider with a real cache and a mocked removal request."""
    mass = MagicMock(cache_path=str(tmp_path))
    mass.config.get_raw_core_config_value.return_value = "INFO"
    mass.cache = CacheController(mass)
    await mass.cache._setup_database()
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.manifest = MagicMock(domain="spotify")
    provider.logger = MagicMock()
    provider.mass = mass
    provider._delete_data = AsyncMock()  # type: ignore[method-assign]
    yield provider
    await mass.cache.close()


def _liked(track_id: str, original_id: str | None = None) -> dict[str, Any]:
    """
    Return a liked song as the me/tracks endpoint lists it.

    :param track_id: The id Spotify lists the song under.
    :param original_id: The id of the liked song itself, when it is listed as a copy.
    """
    track: dict[str, Any] = {
        "id": track_id,
        "name": track_id,
        "duration_ms": 180000,
        "external_urls": {"spotify": f"https://open.spotify.com/track/{track_id}"},
        "is_local": False,
        "is_playable": True,
        "explicit": False,
    }
    if original_id:
        track["linked_from"] = {"id": original_id, "type": "track"}
    return {"added_at": "2026-01-01T00:00:00Z", "track": track}


async def _sync(
    provider: SpotifyProvider, *items: dict[str, Any], error: Exception | None = None
) -> None:
    """
    Read the liked songs of the library to the end.

    :param provider: The provider to read them from.
    :param items: The liked songs Spotify lists.
    :param error: The error the listing breaks off with after those songs.
    """

    async def _iter_items() -> AsyncGenerator[dict[str, Any]]:
        for item in items:
            yield item
        if error:
            raise error

    provider._get_all_items = MagicMock(return_value=_iter_items())  # type: ignore[method-assign]
    async for _ in provider.get_library_tracks():
        pass


async def _removed_ids(provider: SpotifyProvider, track_id: str) -> list[str]:
    """Remove a song from the library, return the track ids the one request named."""
    assert await provider.library_remove(track_id, MediaType.TRACK)
    request = provider._delete_data
    assert isinstance(request, AsyncMock)
    request.assert_awaited_once()
    assert request.await_args is not None
    assert request.await_args.args == ("me/library",)
    uris = request.await_args.kwargs["uris"].split(",")
    assert all(uri.startswith("spotify:track:") for uri in uris)
    return [uri.removeprefix("spotify:track:") for uri in uris]


async def test_removes_the_song_behind_a_copy(provider: SpotifyProvider) -> None:
    """A liked song that Spotify lists as a copy is removed by its own id too."""
    await _sync(provider, _liked("other"), _liked(COPY_ID, ORIGINAL_ID))
    assert await _removed_ids(provider, COPY_ID) == [COPY_ID, ORIGINAL_ID]


async def test_removes_every_song_behind_a_copy(provider: SpotifyProvider) -> None:
    """Two liked songs that Spotify lists as the same copy are removed together."""
    await _sync(provider, _liked(COPY_ID, ORIGINAL_ID), _liked(COPY_ID, OTHER_ORIGINAL_ID))
    assert await _removed_ids(provider, COPY_ID) == [COPY_ID, ORIGINAL_ID, OTHER_ORIGINAL_ID]


async def test_removes_an_ordinary_song_by_its_own_id(provider: SpotifyProvider) -> None:
    """A liked song that is listed as itself is the only one its removal names."""
    await _sync(provider, _liked(COPY_ID, ORIGINAL_ID), _liked("ordinary"))
    assert await _removed_ids(provider, "ordinary") == ["ordinary"]


async def test_removes_a_song_before_the_first_sync(provider: SpotifyProvider) -> None:
    """A song is removed by the given id while the liked songs were never listed."""
    assert await _removed_ids(provider, COPY_ID) == [COPY_ID]


async def test_broken_off_sync_keeps_the_known_songs(provider: SpotifyProvider) -> None:
    """A listing that breaks off half way does not forget the songs of the previous one."""
    await _sync(provider, _liked("other"), _liked(COPY_ID, ORIGINAL_ID))
    with pytest.raises(ResourceTemporarilyUnavailable):
        await _sync(provider, _liked("other"), error=ResourceTemporarilyUnavailable("offline"))
    assert await _removed_ids(provider, COPY_ID) == [COPY_ID, ORIGINAL_ID]


async def test_sync_forgets_a_song_no_longer_liked(provider: SpotifyProvider) -> None:
    """A song that left the liked songs is not named after the next sync."""
    await _sync(provider, _liked(COPY_ID, ORIGINAL_ID), _liked(COPY_ID, OTHER_ORIGINAL_ID))
    await _sync(provider, _liked(COPY_ID, OTHER_ORIGINAL_ID))
    assert await _removed_ids(provider, COPY_ID) == [COPY_ID, OTHER_ORIGINAL_ID]
