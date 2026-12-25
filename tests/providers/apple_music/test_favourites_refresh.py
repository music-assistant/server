"""Tests for refreshing Apple Music favourites on skipped library syncs."""

import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import RetriesExhausted

from music_assistant.models.music_provider import MusicProvider, NothingToSync
from music_assistant.providers.apple_music.constants import FAVOURITES_MARKER_KEY
from music_assistant.providers.apple_music.library import AppleMusicLibraryManager
from music_assistant.providers.apple_music.provider import AppleMusicProvider

MARKER = "10|abc"


def _provider(
    media_type: MediaType, stored_favourites: str | None, favourites: str | Exception
) -> tuple[AppleMusicProvider, AsyncMock, AsyncMock]:
    """Return a bare provider with an unchanged library, plus its cache.set and refresh mocks."""
    cache_set = AsyncMock()
    refresh = AsyncMock()
    # an album marker carries the album tracks setting
    stored_marker = f"{MARKER}|False" if media_type == MediaType.ALBUM else MARKER
    cache = {
        f"library_sync_state.{media_type.value}": {
            "marker": stored_marker,
            "full_sync_at": time.time(),
        },
        FAVOURITES_MARKER_KEY: stored_favourites,
    }
    provider = object.__new__(AppleMusicProvider)
    provider.mass = MagicMock(
        cache=Mock(
            get=AsyncMock(side_effect=lambda key, **_kwargs: cache.get(key)),
            set=cache_set,
            delete=AsyncMock(),
        )
    )
    provider.logger = MagicMock()
    provider.library_sync_album_tracks_enabled = Mock(  # type: ignore[method-assign]
        return_value=False
    )
    favourites_mock = (
        AsyncMock(side_effect=favourites)
        if isinstance(favourites, Exception)
        else AsyncMock(return_value=favourites)
    )
    provider.library_manager = Mock(
        get_sync_marker=AsyncMock(return_value=MARKER),
        get_favourites_marker=favourites_mock,
        refresh_favourites=refresh,
    )
    return provider, cache_set, refresh


@contextmanager
def _patched(user_id: str | None = None) -> Iterator[AsyncMock]:
    super_sync = AsyncMock()
    with (
        patch.object(MusicProvider, "_run_library_sync", super_sync),
        patch.object(AppleMusicProvider, "instance_id", "apple_music--test"),
        patch(
            "music_assistant.models.music_provider.get_current_task",
            return_value=Mock(last_run_user_id=user_id),
        ),
    ):
        yield super_sync


async def test_favourites_marker_takes_automatic_playlists() -> None:
    """Only non-editable playlists without a catalog count, sorted with their modified date."""
    provider = MagicMock()
    provider.api_client.get_all_items = AsyncMock(
        return_value=[
            _playlist("p.fav", False, False, "2026-10-14T10:00:00Z"),
            _playlist("p.own", True, False, "2026-10-13T10:00:00Z"),
            _playlist("p.apple", False, True, "2026-10-12T10:00:00Z"),
            _playlist("p.bought", False, False, "1970-01-01T00:00:00Z"),
        ]
    )
    manager = AppleMusicLibraryManager(provider)

    assert await manager.get_favourites_marker() == (
        "p.bought=1970-01-01T00:00:00Z,p.fav=2026-10-14T10:00:00Z"
    )


async def test_moved_favourites_refresh_tracks_on_skip() -> None:
    """A moved favourites marker refreshes track ratings and stores only the new marker."""
    provider, cache_set, refresh = _provider(MediaType.TRACK, "old", "new")
    with _patched() as super_sync, pytest.raises(NothingToSync):
        await provider.sync_library(MediaType.TRACK)
    super_sync.assert_not_awaited()
    refresh.assert_awaited_once_with(MediaType.TRACK)
    cache_set.assert_awaited_once()
    kwargs = cache_set.call_args.kwargs
    assert kwargs["key"] == FAVOURITES_MARKER_KEY
    assert kwargs["data"] == "new"


@pytest.mark.parametrize("stored_favourites", ["old", None])
async def test_failed_favourites_check_refreshes_tracks_on_skip(
    stored_favourites: str | None,
) -> None:
    """A failing favourites check refreshes track ratings on a skip and stores no marker."""
    provider, cache_set, refresh = _provider(
        MediaType.TRACK, stored_favourites, RetriesExhausted("throttled")
    )
    with _patched() as super_sync, pytest.raises(NothingToSync):
        await provider.sync_library(MediaType.TRACK)
    super_sync.assert_not_awaited()
    refresh.assert_awaited_once_with(MediaType.TRACK)
    cache_set.assert_not_awaited()


async def test_full_track_sync_stores_favourites_marker() -> None:
    """A full track sync stores the favourites marker read before it."""
    provider, cache_set, _ = _provider(MediaType.TRACK, "old", "new")
    with _patched(user_id="user") as super_sync:
        await provider.sync_library(MediaType.TRACK)
    super_sync.assert_awaited_once_with(MediaType.TRACK)
    assert {c.kwargs["key"]: c.kwargs["data"] for c in cache_set.await_args_list}[
        FAVOURITES_MARKER_KEY
    ] == "new"


async def test_unchanged_favourites_skip_without_refresh() -> None:
    """An unchanged favourites marker refreshes nothing and writes no cache."""
    provider, cache_set, refresh = _provider(MediaType.TRACK, "same", "same")
    with _patched(), pytest.raises(NothingToSync):
        await provider.sync_library(MediaType.TRACK)
    refresh.assert_not_awaited()
    cache_set.assert_not_awaited()


async def test_skipped_album_check_refreshes_ratings() -> None:
    """A skipped album check refreshes the album ratings."""
    provider, _, refresh = _provider(MediaType.ALBUM, None, "")
    with _patched(), pytest.raises(NothingToSync):
        await provider.sync_library(MediaType.ALBUM)
    refresh.assert_awaited_once_with(MediaType.ALBUM)


async def test_failed_refresh_still_skips() -> None:
    """A failed refresh keeps the skip and stores nothing, so the next check retries."""
    provider, cache_set, refresh = _provider(MediaType.TRACK, "old", "new")
    refresh.side_effect = RetriesExhausted("throttled")
    with _patched(), pytest.raises(NothingToSync):
        await provider.sync_library(MediaType.TRACK)
    cache_set.assert_not_awaited()


async def test_refresh_favourites_records_ratings() -> None:
    """Catalog and library ids are rated in separate calls and every returned rating is recorded."""
    items = [
        _track(1, "1001"),
        _track(2, "1002"),
        _track(3, "i.lib1"),
        _track(4, "1004", in_library=False),
        _track(5, "1005", instance="apple_music--other"),
    ]

    async def iter_items(*_args: Any) -> AsyncGenerator[Mock]:
        for item in items:
            yield item

    provider = MagicMock(instance_id="apple_music--test")
    provider.mass.music.tracks.iter_library_items_by_prov_id = iter_items
    provider.mass.music.favorites.record_from_provider = AsyncMock()
    ratings = {"1001": True, "i.lib1": False}
    provider.api_client.get_ratings = AsyncMock(
        side_effect=lambda ids, _media_type: {i: ratings[i] for i in ids if i in ratings}
    )
    manager = AppleMusicLibraryManager(provider)

    await manager.refresh_favourites(MediaType.TRACK)

    assert [c.args[0] for c in provider.api_client.get_ratings.await_args_list] == [
        ["1001", "1002"],
        ["i.lib1"],
    ]
    record = provider.mass.music.favorites.record_from_provider
    assert sorted(c.args for c in record.await_args_list) == [
        ("apple_music--test", MediaType.TRACK, 1, True),
        ("apple_music--test", MediaType.TRACK, 3, False),
    ]


def _playlist(item_id: str, can_edit: bool, has_catalog: bool, modified: str) -> dict[str, Any]:
    """Return a library playlist listing row."""
    attributes = {"canEdit": can_edit, "hasCatalog": has_catalog, "lastModifiedDate": modified}
    return {"id": item_id, "attributes": attributes}


def _track(
    item_id: int, prov_item_id: str, in_library: bool = True, instance: str = "apple_music--test"
) -> Mock:
    """Return a library track with one provider mapping."""
    mapping = Mock(item_id=prov_item_id, provider_instance=instance, in_library=in_library)
    return Mock(item_id=str(item_id), provider_mappings=[mapping])
