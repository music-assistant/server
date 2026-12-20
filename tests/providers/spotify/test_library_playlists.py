"""Tests for the Spotify library playlists listing."""

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import RetriesExhausted
from music_assistant_models.media_items import Playlist

from music_assistant.models.music_provider import SYNC_RUN_STATE, SyncRunState
from music_assistant.providers.spotify.provider import SpotifyProvider

LIKED_SONGS_ID = "liked-songs"


def _playlist_obj(playlist_id: str) -> dict[str, Any]:
    """Return a playlist entry as returned by the me/playlists endpoint."""
    return {
        "id": playlist_id,
        "name": playlist_id,
        "collaborative": False,
        "owner": {"id": "someone", "display_name": "Someone"},
        "external_urls": {"spotify": f"https://open.spotify.com/playlist/{playlist_id}"},
        "images": [],
    }


def _listing(ids: list[str]) -> Callable[[int, int], dict[str, Any]]:
    """Return a pager that answers me/playlists with the given playlist ids."""

    def page(offset: int, limit: int) -> dict[str, Any]:
        items = [_playlist_obj(playlist_id) for playlist_id in ids[offset : offset + limit]]
        return {"items": items, "total": len(ids)}

    return page


@pytest.fixture
def provider() -> SpotifyProvider:
    """Return a Spotify provider with only what the library playlists listing needs."""
    prov = object.__new__(SpotifyProvider)
    prov.config = MagicMock(instance_id="spotify--test")
    prov.manifest = MagicMock(domain="spotify")
    prov.logger = MagicMock()
    prov.mass = MagicMock()
    prov._sp_user = None
    prov.dev_session_active = True
    prov._get_liked_songs_playlist = AsyncMock(  # type: ignore[method-assign]
        return_value=Playlist(
            item_id=LIKED_SONGS_ID, provider="spotify--test", name="Liked", provider_mappings=set()
        )
    )
    return prov


def _global_calls(get_data: AsyncMock) -> int:
    """Return how many requests went to the global session."""
    return sum(1 for call in get_data.await_args_list if call.kwargs.get("use_global_session"))


def _serve(
    provider: SpotifyProvider,
    global_ids: list[str],
    dev_ids: list[str],
    global_fails_at: int | None,
) -> AsyncMock:
    """
    Answer me/playlists on both sessions, the global one failing from the given offset.

    :param provider: The provider to answer the requests of.
    :param global_ids: The playlist ids the global session lists.
    :param dev_ids: The playlist ids the dev session lists.
    :param global_fails_at: Offset from which the global session is out of retries, None
        when it never fails.
    """
    global_page, dev_page = _listing(global_ids), _listing(dev_ids)

    async def get_data(_endpoint: str, **kwargs: Any) -> dict[str, Any]:
        offset, limit = kwargs["offset"], kwargs["limit"]
        if kwargs.get("use_global_session"):
            if global_fails_at is not None and offset >= global_fails_at:
                raise RetriesExhausted("Spotify rate limited the shared client")
            return global_page(offset, limit)
        return dev_page(offset, limit)

    mock = AsyncMock(side_effect=get_data)
    provider._get_data = mock  # type: ignore[method-assign]
    return mock


async def _list(provider: SpotifyProvider) -> tuple[list[str], SyncRunState]:
    """List the library playlists within a sync run, returning their ids and the run state."""
    state = SyncRunState()
    token = SYNC_RUN_STATE.set(state)
    try:
        ids = [playlist.item_id async for playlist in provider.get_library_playlists()]
    finally:
        SYNC_RUN_STATE.reset(token)
    return ids, state


async def test_global_listing_does_not_use_the_dev_session(provider: SpotifyProvider) -> None:
    """A global session that answers lists its playlists, and nothing goes to the dev one."""
    get_data = _serve(provider, ["daily", "own"], ["own"], global_fails_at=None)

    ids, state = await _list(provider)

    assert ids == [LIKED_SONGS_ID, "daily", "own"]
    assert all(call.kwargs["use_global_session"] for call in get_data.await_args_list)
    assert not state.incomplete_media_types


async def test_rate_limited_global_session_lists_with_the_dev_session(
    provider: SpotifyProvider,
) -> None:
    """
    A global session out of retries is replaced by the dev session for the listing.

    The dev session leaves out the playlists Spotify generates, so the run is reported
    incomplete and the deletion pass keeps them.
    """
    get_data = _serve(provider, ["daily", "own1", "own2"], ["own1", "own2"], global_fails_at=0)

    ids, state = await _list(provider)

    assert ids == [LIKED_SONGS_ID, "own1", "own2"]
    # nothing more goes to the rate limited global session
    assert _global_calls(get_data) == 1
    assert state.incomplete_media_types == {MediaType.PLAYLIST}


async def test_global_session_failing_partway_lists_no_playlist_twice(
    provider: SpotifyProvider,
) -> None:
    """The dev listing starts over, without the playlists the global pages already listed."""
    global_ids = ["daily", *(f"own{i}" for i in range(60))]
    dev_ids = [f"own{i}" for i in range(60)]
    # the first global page of 50 arrives, the second runs out of retries
    get_data = _serve(provider, global_ids, dev_ids, global_fails_at=50)

    ids, state = await _list(provider)

    assert ids == [LIKED_SONGS_ID, *global_ids]
    dev_offsets = [
        call.kwargs["offset"]
        for call in get_data.await_args_list
        if not call.kwargs.get("use_global_session")
    ]
    assert dev_offsets == [0, 50]
    assert _global_calls(get_data) == 2
    assert state.incomplete_media_types == {MediaType.PLAYLIST}


async def test_rate_limited_global_session_without_dev_session_fails(
    provider: SpotifyProvider,
) -> None:
    """Without a custom Client ID the error of the global session ends the listing."""
    provider.dev_session_active = False
    _serve(provider, ["daily", "own"], ["own"], global_fails_at=0)

    with pytest.raises(RetriesExhausted):
        await _list(provider)
