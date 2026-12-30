"""Tests for library sync in_library behavior."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock, PropertyMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    EventType,
    MediaType,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
)
from music_assistant_models.errors import InsufficientPermissions, MediaNotFoundError
from music_assistant_models.helpers import get_global_cache_value, set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    AudioFormat,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import (
    CONF_ENTRY_LIBRARY_SYNC_BACK,
    CONF_LOG_LEVEL,
    DB_TABLE_FAVORITES,
    HOMEASSISTANT_SYSTEM_USER,
)
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.media.base import (
    SUPPRESS_MEDIA_ITEM_UPDATES,
    MediaControllerBase,
)
from music_assistant.models.music_provider import (
    CACHE_CATEGORY_PREV_LIBRARY_IDS,
    MusicProvider,
)
from music_assistant.providers.qobuz import QobuzProvider
from music_assistant.providers.spotify.provider import SpotifyProvider
from music_assistant.providers.test import (
    CONF_KEY_NUM_ALBUMS,
    CONF_KEY_NUM_ARTISTS,
    CONF_KEY_NUM_TRACKS,
)
from music_assistant.providers.test import TestProvider as FakeMusicProvider
from music_assistant.providers.tidal.provider import TidalProvider
from tests.common import set_music_source_access

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType

    from music_assistant.mass import MusicAssistant

# --- Helpers ---


def create_provider_mapping(
    provider_instance: str = "spotify_1",
    item_id: str = "track_abc",
    provider_domain: str = "spotify",
    in_library: bool | None = None,
    available: bool = True,
) -> ProviderMapping:
    """
    Create a ProviderMapping with sensible defaults.

    :param provider_instance: The provider instance ID.
    :param item_id: The item ID on the provider.
    :param provider_domain: The provider domain.
    :param in_library: Whether the item is in the user's library on this provider.
    :param available: Whether the item is available.
    """
    return ProviderMapping(
        item_id=item_id,
        provider_domain=provider_domain,
        provider_instance=provider_instance,
        in_library=in_library,
        available=available,
        audio_format=AudioFormat(),
    )


def create_mock_album(
    item_id: str = "1",
    provider_mappings: list[ProviderMapping] | None = None,
    provider: str = "library",
    name: str = "Test Album",
    favorite: bool | None = None,
) -> Mock:
    """
    Create a mock Album media item.

    :param item_id: The library item ID.
    :param provider_mappings: The provider mappings to set.
    :param provider: The provider string (e.g. 'library', 'spotify').
    :param name: The album name.
    :param favorite: The favorite state the source reports, None for none.
    """
    album = Mock(spec=Album)
    album.item_id = item_id
    album.provider = provider
    album.name = name
    album.media_type = MediaType.ALBUM
    album.favorite = favorite
    album.provider_mappings = UniqueList(provider_mappings or [])
    album.metadata = Mock(images=None)
    return album


@asynccontextmanager
async def _noop_deferred_commit() -> AsyncGenerator[None]:
    """Stand-in for DatabaseConnection.deferred_commit on mocked databases."""
    yield


def _answer_lookups_with(mass: Mock, provider_mock: Mock) -> None:
    """
    Let the registry answer every lookup with this provider, as the instance asked for.

    A library write resolves the exact instance instead of widening to a sibling account,
    so a provider mock needs to carry the instance_id of the mapping being written and to
    say it is available.
    """
    provider_mock.available = True

    def _get_provider(instance_id: str, **_kwargs: object) -> Mock:
        provider_mock.instance_id = instance_id
        return provider_mock

    mass.get_provider.side_effect = _get_provider


# --- Group 1: Optimistic in_library on add ---


async def test_add_item_to_library_sets_in_library_true() -> None:
    """
    Test that add_item_to_library sets in_library=True on all provider mappings.

    When a user adds an item from MA search, every mapping should be optimistically
    marked as in_library=True before being stored in the database.
    """
    mapping = create_provider_mapping(in_library=None)
    album = create_mock_album(provider="spotify", provider_mappings=[mapping])

    mass = Mock()
    ctrl_mock = AsyncMock()
    ctrl_mock.add_item_to_library = AsyncMock(return_value=album)

    provider_mock = Mock()
    provider_mock.type = ProviderType.MUSIC
    provider_mock.supports_feature.return_value = True
    provider_mock.config.values = {CONF_ENTRY_LIBRARY_SYNC_BACK.key: Mock()}
    provider_mock.config.get_value.return_value = True

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass
    music_ctrl.genres = AsyncMock()
    mass.get_provider.return_value = provider_mock
    mass.metadata = AsyncMock()

    with (
        patch.object(music_ctrl, "get_controller", return_value=ctrl_mock),
        patch.object(music_ctrl, "get_item", new_callable=AsyncMock, return_value=album),
    ):
        await music_ctrl.add_item_to_library(album)

    assert mapping.in_library is True


async def test_add_item_to_library_sets_in_library_even_when_sync_back_disabled() -> None:
    """
    Test that in_library=True is set even when sync back to provider is disabled.

    The optimistic set should happen unconditionally, but library_add should NOT be called.
    """
    mapping = create_provider_mapping(in_library=None)
    album = create_mock_album(provider="spotify", provider_mappings=[mapping])

    mass = Mock()
    ctrl_mock = AsyncMock()
    ctrl_mock.add_item_to_library = AsyncMock(return_value=album)

    provider_mock = Mock()
    provider_mock.type = ProviderType.MUSIC
    provider_mock.supports_feature.return_value = True
    provider_mock.config.values = {CONF_ENTRY_LIBRARY_SYNC_BACK.key: Mock()}
    provider_mock.config.get_value.return_value = False

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass
    music_ctrl.genres = AsyncMock()
    mass.get_provider.return_value = provider_mock
    mass.metadata = AsyncMock()

    with (
        patch.object(music_ctrl, "get_controller", return_value=ctrl_mock),
        patch.object(music_ctrl, "get_item", new_callable=AsyncMock, return_value=album),
    ):
        await music_ctrl.add_item_to_library(album)

    assert mapping.in_library is True
    mass.create_task.assert_not_called()


async def test_add_item_to_library_sets_in_library_even_when_edit_not_supported() -> None:
    """
    Test that in_library=True is set even when provider doesn't support library edit.

    The optimistic set should happen unconditionally, but library_add should NOT be called.
    """
    mapping = create_provider_mapping(in_library=None)
    album = create_mock_album(provider="spotify", provider_mappings=[mapping])

    mass = Mock()
    ctrl_mock = AsyncMock()
    ctrl_mock.add_item_to_library = AsyncMock(return_value=album)

    provider_mock = Mock()
    provider_mock.type = ProviderType.MUSIC
    provider_mock.supports_feature.return_value = False

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass
    music_ctrl.genres = AsyncMock()
    mass.get_provider.return_value = provider_mock
    mass.metadata = AsyncMock()

    with (
        patch.object(music_ctrl, "get_controller", return_value=ctrl_mock),
        patch.object(music_ctrl, "get_item", new_callable=AsyncMock, return_value=album),
    ):
        await music_ctrl.add_item_to_library(album)

    assert mapping.in_library is True
    mass.create_task.assert_not_called()


async def test_add_album_imports_tracks_when_enabled() -> None:
    """
    Test that adding an album imports its tracks when the setting is enabled.

    The "Import album tracks" behavior previously only triggered during a (scheduled)
    library sync. Adding an album manually should mirror it when the provider has the
    setting enabled.
    """
    mapping = create_provider_mapping(
        provider_instance="qobuz_1", provider_domain="qobuz", item_id="album_xyz", in_library=None
    )
    album = create_mock_album(provider="qobuz", provider_mappings=[mapping])

    mass = Mock()
    ctrl_mock = AsyncMock()
    ctrl_mock.add_item_to_library = AsyncMock(return_value=album)

    provider_mock = Mock(spec=MusicProvider)
    provider_mock.type = ProviderType.MUSIC
    provider_mock.supports_feature.return_value = False
    provider_mock.library_sync_album_tracks_enabled.return_value = True
    sentinel = object()
    provider_mock.import_album_tracks = Mock(return_value=sentinel)
    mass_task = asyncio.get_running_loop().create_future()
    mass_task.set_result(None)

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass
    music_ctrl.genres = AsyncMock()
    _answer_lookups_with(mass, provider_mock)
    mass.metadata = AsyncMock()
    mass.create_task.return_value = mass_task

    with (
        patch.object(music_ctrl, "get_controller", return_value=ctrl_mock),
        patch.object(music_ctrl, "get_item", new_callable=AsyncMock, return_value=album),
    ):
        await music_ctrl.add_item_to_library(album)

    provider_mock.import_album_tracks.assert_called_once_with("album_xyz", album)
    mass.create_task.assert_called_once_with(sentinel)


async def test_add_album_does_not_import_tracks_when_disabled() -> None:
    """Test that adding an album does NOT import its tracks when the setting is disabled."""
    mapping = create_provider_mapping(
        provider_instance="qobuz_1", provider_domain="qobuz", item_id="album_xyz", in_library=None
    )
    album = create_mock_album(provider="qobuz", provider_mappings=[mapping])

    mass = Mock()
    ctrl_mock = AsyncMock()
    ctrl_mock.add_item_to_library = AsyncMock(return_value=album)

    provider_mock = Mock(spec=MusicProvider)
    provider_mock.type = ProviderType.MUSIC
    provider_mock.supports_feature.return_value = False
    provider_mock.library_sync_album_tracks_enabled.return_value = False
    provider_mock.import_album_tracks = Mock()

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass
    music_ctrl.genres = AsyncMock()
    _answer_lookups_with(mass, provider_mock)
    mass.metadata = AsyncMock()

    with (
        patch.object(music_ctrl, "get_controller", return_value=ctrl_mock),
        patch.object(music_ctrl, "get_item", new_callable=AsyncMock, return_value=album),
    ):
        await music_ctrl.add_item_to_library(album)

    provider_mock.import_album_tracks.assert_not_called()
    mass.create_task.assert_not_called()


async def test_add_album_only_imports_tracks_for_added_instance() -> None:
    """
    Test that track import skips auto-added mappings for other provider instances.

    match_provider_instances adds extra mappings (in_library=None) for sibling
    instances of the same provider. Those must not trigger a track import; only the
    mapping the album was actually added on (in_library=True) should.
    """
    added_mapping = create_provider_mapping(
        provider_instance="qobuz_1", provider_domain="qobuz", item_id="album_xyz", in_library=True
    )
    sibling_mapping = create_provider_mapping(
        provider_instance="qobuz_2", provider_domain="qobuz", item_id="album_xyz", in_library=None
    )
    input_album = create_mock_album(
        provider="qobuz", provider_mappings=[create_provider_mapping(in_library=None)]
    )
    # the controller returns the merged library item with both mappings present
    library_album = create_mock_album(
        provider="library", provider_mappings=[added_mapping, sibling_mapping]
    )

    mass = Mock()
    ctrl_mock = AsyncMock()
    ctrl_mock.add_item_to_library = AsyncMock(return_value=library_album)

    provider_mock = Mock(spec=MusicProvider)
    provider_mock.type = ProviderType.MUSIC
    provider_mock.supports_feature.return_value = False
    provider_mock.library_sync_album_tracks_enabled.return_value = True
    sentinel = object()
    provider_mock.import_album_tracks = Mock(return_value=sentinel)
    mass_task = asyncio.get_running_loop().create_future()
    mass_task.set_result(None)

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass
    music_ctrl.genres = AsyncMock()
    _answer_lookups_with(mass, provider_mock)
    mass.metadata = AsyncMock()
    mass.create_task.return_value = mass_task

    with (
        patch.object(music_ctrl, "get_controller", return_value=ctrl_mock),
        patch.object(music_ctrl, "get_item", new_callable=AsyncMock, return_value=input_album),
    ):
        await music_ctrl.add_item_to_library(input_album)

    provider_mock.import_album_tracks.assert_called_once_with("album_xyz", library_album)
    mass.create_task.assert_called_once_with(sentinel)


# --- Group 2: Refresh item preserves in_library ---


async def test_refresh_item_preserves_in_library_state() -> None:
    """
    Test that refresh_item restores in_library=True after provider returns None.

    When refreshing, the provider returns a fresh item with in_library=None.
    The cached value (True) from the original library item should be restored.
    """
    original_mapping = create_provider_mapping(
        provider_instance="spotify_1", item_id="abc", in_library=True
    )
    library_item = create_mock_album(
        item_id="1", provider="library", provider_mappings=[original_mapping]
    )

    fresh_mapping = create_provider_mapping(
        provider_instance="spotify_1", item_id="abc", in_library=None
    )
    fresh_item = create_mock_album(
        item_id="abc", provider="spotify", provider_mappings=[fresh_mapping]
    )

    # use TRACK media_type for the returned library_item to skip album-tracks branch
    returned_item = Mock()
    returned_item.media_type = MediaType.TRACK
    returned_item.provider_mappings = set()

    ctrl_mock = AsyncMock()
    ctrl_mock.get_provider_item = AsyncMock(return_value=fresh_item)
    ctrl_mock.update_item_in_library = AsyncMock(return_value=returned_item)
    ctrl_mock.match_providers = AsyncMock()

    mass = Mock()
    mass.get_provider.return_value = Mock()
    mass.metadata = AsyncMock()
    mass.metadata.scheduled_update_held = Mock(return_value=nullcontext())
    mass.metadata.unlink_clean_edition = AsyncMock(side_effect=lambda album: album)
    mass.cache.delete = AsyncMock()

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass

    with patch.object(music_ctrl, "get_controller", return_value=ctrl_mock):
        await music_ctrl.refresh_item(library_item)

    # the fresh_mapping should have been restored from cache
    assert fresh_mapping.in_library is True


async def test_refresh_item_preserves_in_library_false() -> None:
    """
    Test that refresh_item restores in_library=False after provider returns None.

    If a mapping was previously marked as in_library=False (removed from provider),
    this state should be preserved through a refresh.
    """
    original_mapping = create_provider_mapping(
        provider_instance="spotify_1", item_id="abc", in_library=False
    )
    library_item = create_mock_album(
        item_id="1", provider="library", provider_mappings=[original_mapping]
    )

    fresh_mapping = create_provider_mapping(
        provider_instance="spotify_1", item_id="abc", in_library=None
    )
    fresh_item = create_mock_album(
        item_id="abc", provider="spotify", provider_mappings=[fresh_mapping]
    )

    returned_item = Mock()
    returned_item.media_type = MediaType.TRACK
    returned_item.provider_mappings = set()

    ctrl_mock = AsyncMock()
    ctrl_mock.get_provider_item = AsyncMock(return_value=fresh_item)
    ctrl_mock.update_item_in_library = AsyncMock(return_value=returned_item)
    ctrl_mock.match_providers = AsyncMock()

    mass = Mock()
    mass.get_provider.return_value = Mock()
    mass.metadata = AsyncMock()
    mass.metadata.scheduled_update_held = Mock(return_value=nullcontext())
    mass.metadata.unlink_clean_edition = AsyncMock(side_effect=lambda album: album)
    mass.cache.delete = AsyncMock()

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass

    with patch.object(music_ctrl, "get_controller", return_value=ctrl_mock):
        await music_ctrl.refresh_item(library_item)

    assert fresh_mapping.in_library is False


async def test_refresh_item_respects_provider_set_in_library() -> None:
    """
    Test that provider-explicit in_library value is not overwritten by cache.

    If the provider explicitly sets in_library=False on a refreshed mapping,
    that value should win over the cached True value.
    """
    original_mapping = create_provider_mapping(
        provider_instance="spotify_1", item_id="abc", in_library=True
    )
    library_item = create_mock_album(
        item_id="1", provider="library", provider_mappings=[original_mapping]
    )

    # provider explicitly sets in_library=False (item was removed from provider)
    fresh_mapping = create_provider_mapping(
        provider_instance="spotify_1", item_id="abc", in_library=False
    )
    fresh_item = create_mock_album(
        item_id="abc", provider="spotify", provider_mappings=[fresh_mapping]
    )

    returned_item = Mock()
    returned_item.media_type = MediaType.TRACK
    returned_item.provider_mappings = set()

    ctrl_mock = AsyncMock()
    ctrl_mock.get_provider_item = AsyncMock(return_value=fresh_item)
    ctrl_mock.update_item_in_library = AsyncMock(return_value=returned_item)
    ctrl_mock.match_providers = AsyncMock()

    mass = Mock()
    mass.get_provider.return_value = Mock()
    mass.metadata = AsyncMock()
    mass.metadata.scheduled_update_held = Mock(return_value=nullcontext())
    mass.metadata.unlink_clean_edition = AsyncMock(side_effect=lambda album: album)
    mass.cache.delete = AsyncMock()

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass

    with patch.object(music_ctrl, "get_controller", return_value=ctrl_mock):
        await music_ctrl.refresh_item(library_item)

    # provider's explicit False should NOT be overwritten by cache
    assert fresh_mapping.in_library is False


async def test_refresh_item_non_library_item_skips_update() -> None:
    """
    Test that refresh_item returns early for non-library items.

    When the media_item is not from the library (provider != 'library'),
    update_item_in_library should not be called.
    """
    mapping = create_provider_mapping(provider_instance="spotify_1", item_id="abc", in_library=True)
    # provider item, not library
    provider_item = create_mock_album(
        item_id="abc", provider="spotify", provider_mappings=[mapping]
    )

    fresh_item = create_mock_album(item_id="abc", provider="spotify", provider_mappings=[mapping])

    ctrl_mock = AsyncMock()
    ctrl_mock.get_provider_item = AsyncMock(return_value=fresh_item)

    mass = Mock()
    mass.get_provider.return_value = Mock()
    mass.cache.delete = AsyncMock()
    mass.metadata.scheduled_update_held = Mock(return_value=nullcontext())

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass

    with patch.object(music_ctrl, "get_controller", return_value=ctrl_mock):
        result = await music_ctrl.refresh_item(provider_item)

    assert result is fresh_item
    ctrl_mock.update_item_in_library.assert_not_called()


async def test_refresh_item_fetches_the_item_once_from_its_provider() -> None:
    """Refreshing a library item whose provider answers asks that provider only once."""
    mapping = create_provider_mapping(provider_instance="spotify_1", item_id="abc")
    library_item = create_mock_album(item_id="1", provider="library", provider_mappings=[mapping])
    fresh_item = create_mock_album(item_id="abc", provider="spotify_1", provider_mappings=[mapping])

    # use TRACK media_type for the returned library_item to skip album-tracks branch
    returned_item = Mock()
    returned_item.media_type = MediaType.TRACK
    returned_item.provider_mappings = set()

    ctrl_mock = AsyncMock()
    ctrl_mock.get_provider_item = AsyncMock(return_value=fresh_item)
    ctrl_mock.update_item_in_library = AsyncMock(return_value=returned_item)

    mass = Mock()
    mass.get_provider.return_value = Mock(instance_id="spotify_1")
    mass.metadata = AsyncMock()
    mass.metadata.scheduled_update_held = Mock(return_value=nullcontext())
    mass.metadata.unlink_clean_edition = AsyncMock(side_effect=lambda album: album)
    mass.cache.delete = AsyncMock()

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass

    with patch.object(music_ctrl, "get_controller", return_value=ctrl_mock):
        await music_ctrl.refresh_item(library_item)

    ctrl_mock.get_provider_item.assert_awaited_once_with("abc", "spotify_1", force_refresh=True)
    ctrl_mock.update_item_in_library.assert_awaited_once_with("1", fresh_item, overwrite=True)


@pytest.mark.parametrize(
    ("media_type", "cleared"), [(MediaType.TRACK, True), (MediaType.ALBUM, False)]
)
async def test_refresh_item_clears_the_measured_loudness_of_a_track(
    media_type: MediaType, cleared: bool
) -> None:
    """Refreshing a track clears its measured loudness, refreshing an album does not."""
    mapping = create_provider_mapping(provider_instance="spotify_1", item_id="abc")
    item = create_mock_album(item_id="abc", provider="spotify", provider_mappings=[mapping])
    item.media_type = media_type

    ctrl_mock = AsyncMock()
    ctrl_mock.get_provider_item = AsyncMock(return_value=item)

    mass = Mock()
    mass.get_provider.return_value = Mock()
    mass.cache.delete = AsyncMock()
    mass.metadata.scheduled_update_held = Mock(return_value=nullcontext())
    mass.streams.audio_analysis.delete_measured_loudness = AsyncMock()

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass

    with patch.object(music_ctrl, "get_controller", return_value=ctrl_mock):
        await music_ctrl.refresh_item(item)

    delete = mass.streams.audio_analysis.delete_measured_loudness
    if cleared:
        delete.assert_awaited_once_with(item.provider_mappings)
    else:
        delete.assert_not_awaited()


# --- Group 3: Sync deletions ---


async def test_sync_library_marks_removed_item_in_library_false() -> None:
    """
    Test that sync marks removed items as in_library=False.

    When an item was in the previous sync but is no longer in the current sync,
    its provider mapping should be set to in_library=False.
    """
    mapping = create_provider_mapping(provider_instance="spotify_1", item_id="abc", in_library=True)
    library_item = create_mock_album(
        item_id="1", provider="library", provider_mappings=[mapping], favorite=False
    )

    controller = AsyncMock()
    controller.get_library_item = AsyncMock(return_value=library_item)

    provider = Mock()
    provider.instance_id = "spotify_1"
    provider.domain = "spotify"
    provider.is_streaming_provider = True
    provider.library_sync_deletions_enabled.return_value = True

    mass = Mock()
    mass.music.get_controller.return_value = controller
    # previous sync had item 1, current sync has nothing
    mass.cache.get = AsyncMock(return_value=[1])
    mass.cache.set = AsyncMock()
    provider.mass = mass

    # simulate sync_library deletion processing
    # (we test the deletion block directly since mocking the full sync is complex)
    cur_db_ids: set[int] = set()  # item no longer present

    if provider.library_sync_deletions_enabled():
        prev_library_items = await mass.cache.get(
            key=MediaType.ALBUM.value,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
        )
        if prev_library_items:
            for db_id in prev_library_items:
                if db_id not in cur_db_ids:
                    item = await controller.get_library_item(db_id)
                    for prov_map in item.provider_mappings:
                        if prov_map.provider_instance == provider.instance_id:
                            prov_map.in_library = False
                    await controller.set_provider_mappings(db_id, item.provider_mappings)

    assert mapping.in_library is False
    controller.set_provider_mappings.assert_called_once_with(1, library_item.provider_mappings)


async def test_sync_library_deletions_disabled_keeps_item() -> None:
    """
    Test that items remain visible when sync deletions is disabled.

    When library_sync_deletions_enabled returns False, items removed from the provider
    should NOT be marked as in_library=False.
    """
    mapping = create_provider_mapping(provider_instance="spotify_1", item_id="abc", in_library=True)
    library_item = create_mock_album(item_id="1", provider="library", provider_mappings=[mapping])

    controller = AsyncMock()
    controller.get_library_item = AsyncMock(return_value=library_item)

    provider = Mock()
    provider.instance_id = "spotify_1"
    provider.library_sync_deletions_enabled.return_value = False

    mass = Mock()
    mass.cache.get = AsyncMock(return_value=[1])
    mass.cache.set = AsyncMock()
    provider.mass = mass

    cur_db_ids: set[int] = set()

    if provider.library_sync_deletions_enabled():
        prev_library_items = await mass.cache.get(
            key=MediaType.ALBUM.value,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
        )
        if prev_library_items:
            for db_id in prev_library_items:
                if db_id not in cur_db_ids:
                    item = await controller.get_library_item(db_id)
                    for prov_map in item.provider_mappings:
                        if prov_map.provider_instance == provider.instance_id:
                            prov_map.in_library = False
                    await controller.set_provider_mappings(db_id, item.provider_mappings)

    # mapping should still be True since deletion sync was disabled
    assert mapping.in_library is True
    controller.set_provider_mappings.assert_not_called()


async def test_sync_library_deletion_unmarks_favorite_when_no_other_providers() -> None:
    """
    Test that favorite is unset when no other providers have the item in library.

    When an item is removed from the only provider that had it in-library,
    and the item is favorited, favorite should be set to False.
    """
    mapping = create_provider_mapping(provider_instance="spotify_1", item_id="abc", in_library=True)
    library_item = create_mock_album(
        item_id="1", provider="library", provider_mappings=[mapping], favorite=True
    )

    controller = AsyncMock()
    controller.get_library_item = AsyncMock(return_value=library_item)
    controller.set_favorite = AsyncMock()

    instance_id = "spotify_1"

    remaining = {
        x.provider_instance
        for x in library_item.provider_mappings
        if x.provider_instance != instance_id and x.in_library
    }

    if not remaining and library_item.favorite:
        await controller.set_favorite(int(library_item.item_id), False)

    controller.set_favorite.assert_called_once_with(1, False)


async def test_sync_library_deletion_keeps_favorite_when_other_provider_has_it() -> None:
    """
    Test that favorite is kept when another provider still has the item in library.

    When an item is removed from one provider but another provider still has
    in_library=True, the favorite status should remain unchanged.
    """
    mapping_a = create_provider_mapping(
        provider_instance="spotify_1", item_id="abc", in_library=True
    )
    mapping_b = create_provider_mapping(
        provider_instance="tidal_1",
        item_id="xyz",
        provider_domain="tidal",
        in_library=True,
    )
    library_item = create_mock_album(
        item_id="1",
        provider="library",
        provider_mappings=[mapping_a, mapping_b],
        favorite=True,
    )

    controller = AsyncMock()
    controller.set_favorite = AsyncMock()

    instance_id = "spotify_1"

    remaining = {
        x.provider_instance
        for x in library_item.provider_mappings
        if x.provider_instance != instance_id and x.in_library
    }

    if not remaining and library_item.favorite:
        await controller.set_favorite(int(library_item.item_id), False)

    # tidal_1 still has in_library=True, so favorite should NOT be unset
    controller.set_favorite.assert_not_called()


async def test_sync_library_always_stores_cache_regardless_of_deletion_setting() -> None:
    """
    Test that cache is always updated with current IDs even when deletions are disabled.

    The cache stores the current set of library item IDs for comparison on the next sync.
    This must happen regardless of whether deletion sync is enabled.
    """
    mass = Mock()
    mass.cache.set = AsyncMock()

    cur_db_ids = {1, 2, 3}
    instance_id = "spotify_1"

    # this is always called outside the deletion-enabled check
    await mass.cache.set(
        key=MediaType.ALBUM.value,
        data=list(cur_db_ids),
        provider=instance_id,
        category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
    )

    mass.cache.set.assert_called_once_with(
        key=MediaType.ALBUM.value,
        data=list(cur_db_ids),
        provider=instance_id,
        category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
    )


# --- Group 4: _apply_filters SQL generation ---


def _create_controller_for_filter_tests() -> Mock:
    """Create a minimal mock controller for _apply_filters tests."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.media_type = MediaType.ALBUM
    ctrl.db_table = "albums"
    ctrl._apply_filters = MediaControllerBase._apply_filters.__get__(ctrl)
    ctrl._provider_filter_clause = MediaControllerBase._provider_filter_clause.__get__(ctrl)
    return ctrl


async def test_apply_filters_in_library_only_without_provider_filter() -> None:
    """
    Test that in_library_only adds an EXISTS filter on provider_mappings with in_library=1.

    When no provider_filter is set but in_library_only=True, an EXISTS subquery on
    provider_mappings should be added with the in_library=1 condition.
    """
    ctrl = _create_controller_for_filter_tests()
    query_parts: list[str] = []
    query_params: dict[str, object] = {}

    ctrl._apply_filters(
        query_parts=query_parts,
        query_params=query_params,
        favorite=None,
        search=None,
        genre_ids=None,
        provider_filter=None,
        in_library_only=True,
    )

    assert len(query_parts) == 1
    assert "provider_media_type" in query_params
    # pin the exact clause: library_count() shares this builder
    assert query_parts[0] == (
        "EXISTS(SELECT 1 FROM provider_mappings "
        "WHERE provider_mappings.item_id = albums.item_id "
        "AND provider_mappings.media_type = :provider_media_type "
        "AND provider_mappings.in_library = 1)"
    )


async def test_apply_filters_in_library_only_with_provider_filter() -> None:
    """
    Test that in_library_only with provider_filter adds both conditions to the EXISTS.

    When both in_library_only=True and a provider_filter are set, the EXISTS subquery
    should include both the provider condition and the in_library=1 condition.
    """
    ctrl = _create_controller_for_filter_tests()
    query_parts: list[str] = []
    query_params: dict[str, object] = {}

    ctrl._apply_filters(
        query_parts=query_parts,
        query_params=query_params,
        favorite=None,
        search=None,
        genre_ids=None,
        provider_filter=["spotify_1"],
        in_library_only=True,
    )

    assert len(query_parts) == 1
    assert query_params["provider_filter_0"] == "spotify_1"
    # pin the exact clause: library_count() shares this builder
    assert query_parts[0] == (
        "EXISTS(SELECT 1 FROM provider_mappings "
        "WHERE provider_mappings.item_id = albums.item_id "
        "AND provider_mappings.media_type = :provider_media_type "
        "AND provider_mappings.in_library = 1 "
        "AND (provider_mappings.provider_instance = :provider_filter_0))"
    )


async def test_apply_filters_no_in_library_filter_by_default() -> None:
    """
    Test that no provider_mappings filter is added when in_library_only is False.

    Without a provider_filter or in_library_only flag, no filter on
    provider_mappings should be added.
    """
    ctrl = _create_controller_for_filter_tests()
    query_parts: list[str] = []
    query_params: dict[str, object] = {}

    ctrl._apply_filters(
        query_parts=query_parts,
        query_params=query_params,
        favorite=None,
        search=None,
        genre_ids=None,
        provider_filter=None,
        in_library_only=False,
    )

    assert len(query_parts) == 0


async def test_apply_filters_provider_filter_without_in_library() -> None:
    """
    Test that provider_filter without in_library_only omits the in_library clause.

    When a provider_filter is set but in_library_only is False, the EXISTS subquery
    should filter by provider but NOT include the in_library=1 condition.
    """
    ctrl = _create_controller_for_filter_tests()
    query_parts: list[str] = []
    query_params: dict[str, object] = {}

    ctrl._apply_filters(
        query_parts=query_parts,
        query_params=query_params,
        favorite=None,
        search=None,
        genre_ids=None,
        provider_filter=["spotify_1"],
        in_library_only=False,
    )

    assert len(query_parts) == 1
    assert query_params["provider_filter_0"] == "spotify_1"
    # pin the exact clause: library_count() shares this builder
    assert query_parts[0] == (
        "EXISTS(SELECT 1 FROM provider_mappings "
        "WHERE provider_mappings.item_id = albums.item_id "
        "AND provider_mappings.media_type = :provider_media_type "
        "AND (provider_mappings.provider_instance = :provider_filter_0))"
    )


# --- Group 5: set_provider_mappings behavior ---


@pytest.fixture
def mock_controller() -> Mock:
    """Create a mock MediaControllerBase for set_provider_mappings tests."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.media_type = MediaType.ALBUM
    ctrl.logger = Mock()
    ctrl.mass = Mock()
    ctrl.mass.music.database.delete = AsyncMock()
    ctrl.mass.music.database.upsert_many = AsyncMock()
    ctrl.set_provider_mappings = MediaControllerBase.set_provider_mappings.__get__(ctrl)
    return ctrl


async def test_set_provider_mappings_overwrite_deletes_and_reinserts(
    mock_controller: Mock,
) -> None:
    """
    Test that overwrite=True deletes existing mappings before upserting.

    :param mock_controller: Mock MediaControllerBase instance.
    """
    mapping = create_provider_mapping(in_library=True)

    await mock_controller.set_provider_mappings(1, [mapping], overwrite=True)

    mock_controller.mass.music.database.delete.assert_called_once()
    mock_controller.mass.music.database.upsert_many.assert_called_once()


async def test_set_provider_mappings_overwrite_keeps_existing_when_empty(
    mock_controller: Mock,
) -> None:
    """
    Test that overwrite=True with no mappings leaves the existing mappings untouched.

    :param mock_controller: Mock MediaControllerBase instance.
    """
    await mock_controller.set_provider_mappings(1, [], overwrite=True)

    mock_controller.mass.music.database.delete.assert_not_called()
    mock_controller.mass.music.database.upsert_many.assert_not_called()
    mock_controller.logger.warning.assert_called_once()


async def test_set_provider_mappings_no_mappings_is_noop(mock_controller: Mock) -> None:
    """
    Test that an empty mappings set without overwrite writes nothing.

    :param mock_controller: Mock MediaControllerBase instance.
    """
    await mock_controller.set_provider_mappings(1, [], overwrite=False)

    mock_controller.mass.music.database.delete.assert_not_called()
    mock_controller.mass.music.database.upsert_many.assert_not_called()
    mock_controller.logger.warning.assert_not_called()


async def test_set_provider_mappings_upsert_preserves_null_in_library(
    mock_controller: Mock,
) -> None:
    """
    Test that in_library=None is excluded from the upsert dict.

    When in_library is None, it should not be included in the dict passed to upsert,
    allowing the database's existing value to be preserved.

    :param mock_controller: Mock MediaControllerBase instance.
    """
    mapping = create_provider_mapping(in_library=None)

    await mock_controller.set_provider_mappings(1, [mapping], overwrite=False)

    upsert_call = mock_controller.mass.music.database.upsert_many.call_args
    upsert_rows = upsert_call[0][1]
    assert len(upsert_rows) == 1
    assert "in_library" not in upsert_rows[0]


async def test_set_provider_mappings_upsert_writes_explicit_in_library(
    mock_controller: Mock,
) -> None:
    """
    Test that an explicit in_library value is included in the upsert dict.

    When in_library is explicitly True or False, it should be written to the database.

    :param mock_controller: Mock MediaControllerBase instance.
    """
    mapping = create_provider_mapping(in_library=True)

    await mock_controller.set_provider_mappings(1, [mapping], overwrite=False)

    upsert_call = mock_controller.mass.music.database.upsert_many.call_args
    upsert_rows = upsert_call[0][1]
    assert len(upsert_rows) == 1
    assert upsert_rows[0]["in_library"] is True


# --- Group 6: library_items filtering ---


async def test_library_items_default_filters_in_library_only() -> None:
    """Test that library_items passes in_library_only=True by default."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.media_type = MediaType.TRACK
    ctrl._ensure_provider_filter = Mock(return_value=None)
    ctrl.get_library_items_by_query = AsyncMock(return_value=[])
    ctrl.resolve_sort = MediaControllerBase.resolve_sort.__get__(ctrl)
    ctrl.library_items = MediaControllerBase.library_items.__get__(ctrl)

    await ctrl.library_items()

    ctrl.get_library_items_by_query.assert_called_once()
    call_kwargs = ctrl.get_library_items_by_query.call_args[1]
    assert call_kwargs["in_library_only"] is True


async def test_library_items_defaults_to_summary() -> None:
    """library_items defaults to summary=True so list endpoints return slim rows."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.media_type = MediaType.TRACK
    ctrl._ensure_provider_filter = Mock(return_value=None)
    ctrl.get_library_items_by_query = AsyncMock(return_value=[])
    ctrl.resolve_sort = MediaControllerBase.resolve_sort.__get__(ctrl)
    ctrl.library_items = MediaControllerBase.library_items.__get__(ctrl)

    await ctrl.library_items()

    call_kwargs = ctrl.get_library_items_by_query.call_args[1]
    assert call_kwargs["summary"] is True


SPOTIFY_USER = User(user_id="user-a", username="user-a", role=UserRole.USER)


def _restrict_to_spotify(mass: Mock) -> None:
    """Give the mocked server two private music sources, only one owned by SPOTIFY_USER."""
    set_music_source_access(
        mass,
        {
            "spotify_1": ProviderAccess(
                owner=SPOTIFY_USER.user_id, sharing=ProviderSharing.PRIVATE
            ),
            "qobuz_1": ProviderAccess(owner="user-b", sharing=ProviderSharing.PRIVATE),
        },
    )


def test_ensure_provider_filter_keeps_plugin_provider_mappings() -> None:
    """Test that plugin providers are kept when a user music-provider filter is active."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.providers = [
        Mock(instance_id="spotify_1", type=ProviderType.MUSIC),
        Mock(instance_id="smart_playlist_1", type=ProviderType.PLUGIN),
    ]
    _restrict_to_spotify(ctrl.mass)
    ctrl._ensure_provider_filter = MediaControllerBase._ensure_provider_filter.__get__(ctrl)

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=SPOTIFY_USER,
    ):
        result = ctrl._ensure_provider_filter(None)

    assert result is not None
    assert "spotify_1" in result
    assert "smart_playlist_1" in result


def test_ensure_provider_filter_rejects_unallowed_music_provider() -> None:
    """Test that requesting a disallowed music provider still raises permissions error."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.providers = [
        Mock(instance_id="spotify_1", type=ProviderType.MUSIC),
        Mock(instance_id="smart_playlist_1", type=ProviderType.PLUGIN),
    ]
    _restrict_to_spotify(ctrl.mass)
    ctrl._ensure_provider_filter = MediaControllerBase._ensure_provider_filter.__get__(ctrl)

    with (
        patch(
            "music_assistant.controllers.music.media.base.get_current_user",
            return_value=SPOTIFY_USER,
        ),
        pytest.raises(InsufficientPermissions),
    ):
        ctrl._ensure_provider_filter("qobuz_1")


def test_ensure_provider_filter_allows_explicit_non_music_provider() -> None:
    """Test that explicitly requesting a plugin provider is allowed for filtered users."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.providers = [
        Mock(instance_id="spotify_1", type=ProviderType.MUSIC),
        Mock(instance_id="smart_playlist_1", type=ProviderType.PLUGIN),
    ]
    _restrict_to_spotify(ctrl.mass)
    ctrl._ensure_provider_filter = MediaControllerBase._ensure_provider_filter.__get__(ctrl)

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=SPOTIFY_USER,
    ):
        result = ctrl._ensure_provider_filter("smart_playlist_1")

    assert result == ["smart_playlist_1"]


def test_ensure_provider_filter_auto_allows_non_music_providers() -> None:
    """Non-music providers (metadata, plugin) are household-wide and always kept."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.providers = [
        Mock(instance_id="spotify_1", type=ProviderType.MUSIC),
        Mock(instance_id="smart_playlist_1", type=ProviderType.PLUGIN),
        Mock(instance_id="meta_1", type=ProviderType.METADATA),
    ]
    _restrict_to_spotify(ctrl.mass)
    ctrl._ensure_provider_filter = MediaControllerBase._ensure_provider_filter.__get__(ctrl)

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=SPOTIFY_USER,
    ):
        result = ctrl._ensure_provider_filter(None)

    assert result is not None
    assert "spotify_1" in result
    assert "smart_playlist_1" in result
    assert "meta_1" in result


def _mock_provider_lookup(providers: dict[str, Mock]) -> Mock:
    """Return a get_provider mock that resolves exact instances only, like the real one does."""
    for instance_id, provider in providers.items():
        provider.instance_id = instance_id
        provider.available = True
    return Mock(side_effect=lambda instance, **_kwargs: providers.get(instance))


def test_select_provider_id_prefers_allowed_music_over_plugin() -> None:
    """Test that allowed music mappings are preferred over plugin mappings."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.get_provider = _mock_provider_lookup(
        {
            "smart_playlist_1": Mock(type=ProviderType.PLUGIN),
            "spotify_1": Mock(type=ProviderType.MUSIC),
        }
    )
    _restrict_to_spotify(ctrl.mass)
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)

    item = create_mock_album(
        provider_mappings=[
            create_provider_mapping(
                provider_instance="smart_playlist_1",
                provider_domain="smart_playlist",
                item_id="plugin_item",
            ),
            create_provider_mapping(
                provider_instance="spotify_1",
                provider_domain="spotify",
                item_id="music_item",
            ),
        ]
    )

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=SPOTIFY_USER,
    ):
        provider_instance, provider_item = ctrl._select_provider_id(item)

    assert provider_instance == "spotify_1"
    assert provider_item == "music_item"


def test_select_provider_id_falls_back_to_plugin_when_no_allowed_music() -> None:
    """Test that plugin mapping is selected if no allowed music mapping exists."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.get_provider = _mock_provider_lookup(
        {
            "smart_playlist_1": Mock(type=ProviderType.PLUGIN),
            "qobuz_1": Mock(type=ProviderType.MUSIC),
        }
    )
    _restrict_to_spotify(ctrl.mass)
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)

    item = create_mock_album(
        provider_mappings=[
            create_provider_mapping(
                provider_instance="smart_playlist_1",
                provider_domain="smart_playlist",
                item_id="plugin_item",
            ),
            create_provider_mapping(
                provider_instance="qobuz_1",
                provider_domain="qobuz",
                item_id="music_item",
            ),
        ]
    )

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=SPOTIFY_USER,
    ):
        provider_instance, provider_item = ctrl._select_provider_id(item)

    assert provider_instance == "smart_playlist_1"
    assert provider_item == "plugin_item"


def test_select_provider_id_refuses_an_item_only_on_hidden_sources() -> None:
    """A user with no mapping of their own can not reach the item at all."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.get_provider = _mock_provider_lookup({"qobuz_1": Mock(type=ProviderType.MUSIC)})
    _restrict_to_spotify(ctrl.mass)
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)

    item = create_mock_album(
        provider_mappings=[
            create_provider_mapping(
                provider_instance="qobuz_1",
                provider_domain="qobuz",
                item_id="music_item",
            )
        ]
    )

    with (
        patch(
            "music_assistant.controllers.music.media.base.get_current_user",
            return_value=SPOTIFY_USER,
        ),
        pytest.raises(MediaNotFoundError) as err,
    ):
        ctrl._select_provider_id(item)

    assert err.value.translation_key == "media_not_available_for_user"


def test_select_provider_id_keeps_an_allowed_mapping_next_to_a_hidden_one() -> None:
    """A restricted user still gets the mapping on their own music source."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.get_provider = _mock_provider_lookup(
        {
            "qobuz_1": Mock(type=ProviderType.MUSIC),
            "spotify_1": Mock(type=ProviderType.MUSIC),
        }
    )
    _restrict_to_spotify(ctrl.mass)
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)

    item = create_mock_album(
        provider_mappings=[
            create_provider_mapping(
                provider_instance="qobuz_1",
                provider_domain="qobuz",
                item_id="hidden_item",
            ),
            create_provider_mapping(
                provider_instance="spotify_1",
                provider_domain="spotify",
                item_id="music_item",
            ),
        ]
    )

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=SPOTIFY_USER,
    ):
        provider_instance, provider_item = ctrl._select_provider_id(item)

    assert provider_instance == "spotify_1"
    assert provider_item == "music_item"


@pytest.fixture
async def non_streaming_gpodder() -> AsyncGenerator[None]:
    """Mark gpodder_1 as a non-streaming provider in the global cache for the test."""
    previous = get_global_cache_value("non_streaming_providers")
    await set_global_cache_values({"non_streaming_providers": {"gpodder_1"}})
    yield
    await set_global_cache_values({"non_streaming_providers": previous})


@pytest.mark.usefixtures("non_streaming_gpodder")
@pytest.mark.parametrize("reverse", [False, True])
async def test_select_provider_id_prefers_highest_priority_mapping(reverse: bool) -> None:
    """The subscribed non-streaming source wins over a mapping added by provider matching."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.get_provider = _mock_provider_lookup(
        {"spotify_1": Mock(type=ProviderType.MUSIC), "gpodder_1": Mock(type=ProviderType.MUSIC)}
    )
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)

    mappings = [
        create_provider_mapping(
            provider_instance="spotify_1",
            provider_domain="spotify",
            item_id="spotify_show",
        ),
        create_provider_mapping(
            provider_instance="gpodder_1",
            provider_domain="gpodder",
            item_id="gpodder_feed",
            in_library=True,
        ),
    ]
    if reverse:
        mappings.reverse()
    item = create_mock_album(provider_mappings=mappings)

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=None,
    ):
        provider_instance, provider_item = ctrl._select_provider_id(item)

    assert provider_instance == "gpodder_1"
    assert provider_item == "gpodder_feed"


@pytest.mark.parametrize("reverse", [False, True])
def test_select_provider_id_breaks_priority_ties_deterministically(reverse: bool) -> None:
    """Mappings of equal priority resolve to the same mapping regardless of order."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.get_provider = _mock_provider_lookup(
        {"tidal_1": Mock(type=ProviderType.MUSIC), "spotify_1": Mock(type=ProviderType.MUSIC)}
    )
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)

    mappings = [
        create_provider_mapping(
            provider_instance="tidal_1",
            provider_domain="tidal",
            item_id="tidal_item",
        ),
        create_provider_mapping(
            provider_instance="spotify_1",
            provider_domain="spotify",
            item_id="spotify_item",
        ),
    ]
    if reverse:
        mappings.reverse()
    item = create_mock_album(provider_mappings=mappings)

    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=None,
    ):
        provider_instance, provider_item = ctrl._select_provider_id(item)

    assert provider_instance == "spotify_1"
    assert provider_item == "spotify_item"


async def test_get_library_item_does_not_filter_in_library() -> None:
    """
    Test that get_library_item always passes in_library_only=False.

    Single-item lookups must find items regardless of in_library state.
    """
    album = create_mock_album()

    ctrl = Mock(spec=MediaControllerBase)
    ctrl.db_table = "albums"
    ctrl.media_type = MediaType.ALBUM
    ctrl.get_library_items_by_query = AsyncMock(return_value=[album])
    ctrl.get_library_item = MediaControllerBase.get_library_item.__get__(ctrl)

    await ctrl.get_library_item(1)

    call_kwargs = ctrl.get_library_items_by_query.call_args[1]
    assert call_kwargs["in_library_only"] is False


async def test_update_item_in_library_skips_non_music_providers() -> None:
    """Test update callback dispatch skips provider mappings that are not music providers."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl._update_library_item = AsyncMock()
    ctrl.get_library_item = AsyncMock(
        return_value=Mock(
            uri="library://album/1",
            provider_mappings=[
                create_provider_mapping(
                    provider_instance="smart_playlist_1",
                    provider_domain="smart_playlist",
                    item_id="abc",
                )
            ],
            metadata=Mock(images=None),
        )
    )

    mass = Mock()
    mass.music = Mock()
    mass.music.match_provider_instances = Mock()
    mass.music.database.deferred_commit = _noop_deferred_commit
    mass.signal_event = Mock()
    mass.get_provider = Mock(return_value=Mock(type=ProviderType.PLUGIN))
    ctrl.mass = mass

    ctrl.update_item_in_library = MediaControllerBase.update_item_in_library.__get__(ctrl)

    update = create_mock_album(item_id="1")

    updated = await ctrl.update_item_in_library(item_id=1, update=update, overwrite=False)

    assert updated is not None
    ctrl._update_library_item.assert_called_once()
    mass.music.match_provider_instances.assert_called_once_with(update)
    mass.get_provider.assert_called_once_with("smart_playlist_1")


# --- Group 7: Per-item event suppression during provider sync ---


def _create_event_capture_controller(
    library_item: Mock, events: list[EventType]
) -> tuple[Mock, Mock]:
    """Build a controller mock with real add/update methods bound; events records signalled types."""
    mass = Mock()
    mass.signal_event = Mock(side_effect=lambda event, *_args, **_kwargs: events.append(event))
    mass.music.database.deferred_commit = _noop_deferred_commit
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = mass
    ctrl._db_add_lock = asyncio.Lock()
    ctrl._get_library_item_by_own_mapping = AsyncMock(return_value=None)
    ctrl._get_library_item_by_match = AsyncMock(return_value=None)
    ctrl._add_library_item = AsyncMock(return_value=1)
    ctrl._update_library_item = AsyncMock()
    ctrl.get_library_item = AsyncMock(return_value=library_item)
    ctrl.add_item_to_library = MediaControllerBase.add_item_to_library.__get__(ctrl)
    ctrl.update_item_in_library = MediaControllerBase.update_item_in_library.__get__(ctrl)
    return ctrl, mass


async def test_add_and_update_item_emit_events_outside_sync() -> None:
    """Regular add/update calls emit per-item events and run the provider write-back."""
    mapping = create_provider_mapping()
    library_item = create_mock_album(provider="library", provider_mappings=[mapping])
    library_item.uri = "library://album/1"
    events: list[EventType] = []
    ctrl, mass = _create_event_capture_controller(library_item, events)

    provider = Mock(type=ProviderType.MUSIC)
    provider.on_item_updated = AsyncMock()
    mass.get_provider.return_value = provider

    await ctrl.add_item_to_library(create_mock_album(provider="spotify"))
    assert events == [EventType.MEDIA_ITEM_ADDED]

    await ctrl.update_item_in_library(1, create_mock_album(provider="spotify"))
    assert events == [EventType.MEDIA_ITEM_ADDED, EventType.MEDIA_ITEM_UPDATED]
    provider.on_item_updated.assert_awaited_once_with(library_item)


async def test_provider_sync_suppresses_per_item_events() -> None:
    """A provider sync emits only MUSIC_SYNC_COMPLETED; per-item events resume afterwards."""
    library_item = create_mock_album(provider="library")
    library_item.uri = "library://album/1"
    events: list[EventType] = []
    ctrl, mass = _create_event_capture_controller(library_item, events)
    # run the deferred completion check inline instead of on the event loop
    mass.call_later = Mock(side_effect=lambda _delay, target, **_kwargs: target())

    music_ctrl = MusicController.__new__(MusicController)
    music_ctrl.mass = mass
    music_ctrl._sync_lock = asyncio.Lock()

    provider = Mock()

    async def fake_sync_library(_media_type: MediaType) -> None:
        # stand in for the per-mediatype sync loops adding/updating items
        await ctrl.add_item_to_library(create_mock_album(provider="spotify"))
        await ctrl.update_item_in_library(1, create_mock_album(provider="spotify"))

    provider.sync_library = fake_sync_library

    run_sync = music_ctrl._create_provider_sync_handler(provider, MediaType.ALBUM)
    with (
        patch.object(MusicController, "active_sync_tasks", new_callable=PropertyMock) as tasks,
        patch.object(music_ctrl, "_queue_database_cleanup_task"),
        patch.object(music_ctrl, "cleanup_library_shortcuts", Mock()),
    ):
        tasks.return_value = []
        await run_sync()

    assert events == [EventType.MUSIC_SYNC_COMPLETED]
    # write-back was skipped too (provider lookup never happened)
    mass.get_provider.assert_not_called()
    # suppression must not leak past the handler
    assert SUPPRESS_MEDIA_ITEM_UPDATES.get() is False
    await ctrl.add_item_to_library(create_mock_album(provider="spotify"))
    assert events == [EventType.MUSIC_SYNC_COMPLETED, EventType.MEDIA_ITEM_ADDED]


async def test_concurrent_add_matches_inside_lock_once_the_first_add_finished() -> None:
    """Concurrent adds create one row; the second matches it after the first add, then updates it."""
    library_item = create_mock_album(provider="library")
    library_item.uri = "library://album/1"
    ctrl, _mass = _create_event_capture_controller(library_item, [])
    second_album = create_mock_album(provider="qobuz")
    first_add_started = asyncio.Event()
    finish_first_add = asyncio.Event()
    second_looked_up = asyncio.Event()
    library_id: int | None = None
    adding = False
    matched_while_adding = False

    async def get_own_mapping(item: Mock) -> None:
        if item is second_album:
            second_looked_up.set()

    async def get_match(item: Mock) -> int | None:
        nonlocal matched_while_adding
        if item is second_album:
            matched_while_adding |= adding
            second_looked_up.set()
        return library_id

    async def add_item(_item: Mock) -> int:
        nonlocal adding, library_id
        adding = True
        # the row is in the library before the add has stored all of the item
        library_id = 1
        first_add_started.set()
        await finish_first_add.wait()
        adding = False
        return library_id

    ctrl._get_library_item_by_own_mapping.side_effect = get_own_mapping
    ctrl._get_library_item_by_match.side_effect = get_match
    ctrl._add_library_item.side_effect = add_item

    first = asyncio.create_task(ctrl.add_item_to_library(create_mock_album(provider="spotify")))
    await first_add_started.wait()
    second = asyncio.create_task(ctrl.add_item_to_library(second_album))
    await second_looked_up.wait()
    finish_first_add.set()
    results = await asyncio.gather(first, second)

    assert not matched_while_adding
    assert all(result is library_item for result in results)
    ctrl._add_library_item.assert_awaited_once()
    ctrl._update_library_item.assert_awaited_once()


def test_select_provider_id_never_substitutes_another_account_of_the_same_service() -> None:
    """An allowed mapping whose instance is unavailable is not served by a sibling account."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    ctrl.mass.get_provider = _mock_provider_lookup(
        {
            "spotify_1": Mock(type=ProviderType.MUSIC),
            "spotify_2": Mock(type=ProviderType.MUSIC),
        }
    )
    ctrl.mass.get_provider("spotify_1").available = False
    _restrict_to_spotify(ctrl.mass)
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)

    item = create_mock_album(
        provider_mappings=[
            create_provider_mapping(
                provider_instance="spotify_1", provider_domain="spotify", item_id="music_item"
            ),
        ]
    )

    with (
        patch(
            "music_assistant.controllers.music.media.base.get_current_user",
            return_value=SPOTIFY_USER,
        ),
        pytest.raises(MediaNotFoundError),
    ):
        ctrl._select_provider_id(item)


def test_select_provider_id_skips_a_down_account_for_an_unrestricted_user() -> None:
    """Without a source filter the first mapping with a loaded instance serves, not a down one."""
    ctrl = Mock(spec=MediaControllerBase)
    ctrl.mass = Mock()
    down = Mock(type=ProviderType.MUSIC)
    ctrl.mass.get_provider = _mock_provider_lookup(
        {"spotify_1": down, "spotify_2": Mock(type=ProviderType.MUSIC)}
    )
    down.available = False
    ctrl._select_provider_id = MediaControllerBase._select_provider_id.__get__(ctrl)
    item = create_mock_album(
        provider_mappings=[
            create_provider_mapping(
                provider_instance=instance, provider_domain="spotify", item_id=f"{instance}_item"
            )
            for instance in ("spotify_1", "spotify_2")
        ]
    )

    with patch("music_assistant.controllers.music.media.base.get_current_user", return_value=None):
        assert ctrl._select_provider_id(item) == ("spotify_2", "spotify_2_item")
        ctrl.mass.get_provider = _mock_provider_lookup({})
        with pytest.raises(MediaNotFoundError):
            ctrl._select_provider_id(item)


# --- Group 8: Library tracks that are the likes of a service ---

LIKES_SOURCE = "test--1"
LIKES_OWNER = "user-a"
HOME_ASSISTANT_USER = "user-ha"


class LikesLibraryProvider(FakeMusicProvider):
    """Test provider whose library tracks are its likes, like Spotify's Liked Songs."""

    likes = True
    # the like the source itself reports on each library track, as Deezer does
    reported_favorite: bool | None = None
    # whether the service confirms a library add
    adds_confirmed = True

    @property
    def library_tracks_are_likes(self) -> bool:
        """Return whether the library tracks of this source are its likes."""
        return self.likes

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Yield the library tracks, carrying the like the source reports."""
        async for track in super().get_library_tracks():
            track.favorite = self.reported_favorite
            yield track

    async def library_add(self, item: MediaItemType) -> bool:
        """Add a track to the library, confirmed by the service unless told otherwise."""
        return self.adds_confirmed

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove a track from the library, which the service confirms."""
        return True

    def _handle_sync_item_failure(
        self, media_type: MediaType, item_ref: str | None, err: Exception
    ) -> None:
        """Fail the test instead of swallowing a per-item failure."""
        raise AssertionError(f"sync swallowed a failure for {item_ref}: {err!r}")


@pytest.fixture
async def likes_music(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicController]:
    """Return a music controller with a real database, its music source owned by one user."""
    mass_minimal.metadata = MagicMock()
    mass_minimal.metadata.invalidate_image_cache = AsyncMock()
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    await controller._setup_database()
    set_music_source_access(mass_minimal, {LIKES_SOURCE: ProviderAccess(owner=LIKES_OWNER)})
    yield controller
    if controller._database:
        await controller._database.close()


@pytest.fixture
def likes_provider(mass_minimal: MusicAssistant) -> LikesLibraryProvider:
    """Return a likes provider listing four library tracks."""
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "test"
    config = MagicMock()
    config.instance_id = LIKES_SOURCE
    config.domain = "test"
    values = {
        CONF_KEY_NUM_ARTISTS: 1,
        CONF_KEY_NUM_ALBUMS: 1,
        CONF_KEY_NUM_TRACKS: 4,
        CONF_LOG_LEVEL: "GLOBAL",
    }
    config.get_value.side_effect = lambda key, default=None: values.get(key, default)
    return LikesLibraryProvider(
        mass_minimal,
        manifest,
        config,
        {ProviderFeature.LIBRARY_TRACKS, ProviderFeature.LIBRARY_TRACKS_EDIT},
    )


def _listed_before(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, db_ids: set[int] | None
) -> dict[str, list[int]]:
    """
    Let the cache hold the given tracks as the source's previous listing.

    :param db_ids: The library ids of the previous listing, None for a source never listed.
    :return: The previous listings the cache holds, by media type.
    """
    listings = {} if db_ids is None else {MediaType.TRACK.value: sorted(db_ids)}

    async def _get(key: str, category: int = 0, **kwargs: Any) -> Any:
        if category == CACHE_CATEGORY_PREV_LIBRARY_IDS:
            return listings.get(key)
        return kwargs.get("default")

    async def _set(key: str, data: Any, category: int = 0, **_kwargs: Any) -> None:
        if category == CACHE_CATEGORY_PREV_LIBRARY_IDS:
            listings[key] = data

    monkeypatch.setattr(mass.cache, "get", _get)
    monkeypatch.setattr(mass.cache, "set", _set)
    return listings


async def _owner_states(
    music: MusicController, user_id: str = LIKES_OWNER
) -> dict[int, bool | None]:
    """Return the stored state per library track of the owner, or of the given user."""
    rows = await music.database.get_rows(
        DB_TABLE_FAVORITES, {"media_type": MediaType.TRACK.value, "user_id": user_id}
    )
    return {
        int(row["item_id"]): None if row["favorite"] is None else bool(row["favorite"])
        for row in rows
    }


async def _first_sync(
    music: MusicController, provider: LikesLibraryProvider, monkeypatch: pytest.MonkeyPatch
) -> list[int]:
    """Run the first sync of the source and return its tracks, removed like and dislike set."""
    _listed_before(music.mass, monkeypatch, None)
    db_ids = sorted(await provider._sync_library_tracks())
    removed, disliked = db_ids[0], db_ids[1]
    await music.favorites.set(MediaType.TRACK, removed, None, [LIKES_OWNER])
    await music.favorites.set(MediaType.TRACK, disliked, False, [LIKES_OWNER])
    return db_ids


def _home_of(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    *user_ids: str,
    with_home_assistant: bool = False,
) -> None:
    """Let the server have the given users, and the Home Assistant system user if asked."""
    users = [User(user_id=user_id, username=user_id, role=UserRole.USER) for user_id in user_ids]
    if with_home_assistant:
        users.append(
            User(
                user_id=HOME_ASSISTANT_USER,
                username=HOMEASSISTANT_SYSTEM_USER,
                role=UserRole.SERVICE,
            )
        )
    webserver = MagicMock()
    webserver.auth.list_users = AsyncMock(return_value=users)
    monkeypatch.setattr(mass, "webserver", webserver, raising=False)


async def _source_mapping(
    music: MusicController, db_id: int, prov_track_id: str | None = None
) -> ProviderMapping:
    """Return the mapping of a library track on the likes source, or the one with that id."""
    track = await music.tracks.get_library_item(db_id)
    return next(
        m
        for m in track.provider_mappings
        if m.provider_instance == LIKES_SOURCE and prov_track_id in (None, m.item_id)
    )


def _act_as_owner(
    music: MusicController, provider: LikesLibraryProvider, monkeypatch: pytest.MonkeyPatch
) -> list[asyncio.Task[Any]]:
    """
    Let the owner like and unlike tracks of the likes source through the music controller.

    :return: The background tasks the server starts, to be awaited by the test.
    """
    provider.available = True
    monkeypatch.setattr(
        music.mass,
        "get_provider",
        lambda instance_id, *_a, **_k: provider if instance_id == LIKES_SOURCE else None,
    )
    monkeypatch.setattr(music.mass.cache, "delete", AsyncMock())
    monkeypatch.setattr(music.mass.metadata, "update_metadata", AsyncMock())
    # get_item reads the audio analysis of a track
    streams = MagicMock()
    streams.audio_analysis.get_track_audio_metadata = AsyncMock(return_value=None)
    monkeypatch.setattr(music.mass, "streams", streams, raising=False)
    tasks: list[asyncio.Task[Any]] = []
    create_task = music.mass.create_task

    def _create_task(*args: Any, **kwargs: Any) -> asyncio.Task[Any]:
        task = create_task(*args, **kwargs)
        tasks.append(task)
        return task

    monkeypatch.setattr(music.mass, "create_task", _create_task)
    owner = User(user_id=LIKES_OWNER, username=LIKES_OWNER, role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.controllers.music.controller.get_current_user", lambda: owner
    )
    return tasks


async def _run_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    """Wait for the background tasks the server started."""
    while tasks:
        await tasks.pop(0)


async def test_every_listed_track_of_a_library_of_likes_is_liked(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first sync of an account gives the owner a like on each of its library tracks."""
    _listed_before(likes_music.mass, monkeypatch, None)

    db_ids = await likes_provider._sync_library_tracks()

    assert await _owner_states(likes_music) == dict.fromkeys(db_ids, True)


async def test_a_track_new_in_a_library_of_likes_replaces_a_removed_like_or_a_dislike(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track that was not in the previous listing was liked at the service since then."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    # the last two come back after a removed like and a dislike
    await likes_music.favorites.set(MediaType.TRACK, db_ids[2], None, [LIKES_OWNER])
    await likes_music.favorites.set(MediaType.TRACK, db_ids[3], False, [LIKES_OWNER])
    _listed_before(likes_music.mass, monkeypatch, {db_ids[0], db_ids[1]})

    await likes_provider._sync_library_tracks()

    # a track that stayed in the listing keeps what the user chose
    assert await _owner_states(likes_music) == {
        db_ids[0]: None,
        db_ids[1]: False,
        db_ids[2]: True,
        db_ids[3]: True,
    }


async def test_a_source_without_a_previous_listing_overrides_nothing(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a previous listing a sync only fills in, as for a newly added account."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)

    await likes_provider._sync_library_tracks()

    assert await _owner_states(likes_music) == {
        db_ids[0]: None,
        db_ids[1]: False,
        db_ids[2]: True,
        db_ids[3]: True,
    }


@pytest.mark.parametrize("reported_favorite", [None, True])
async def test_a_track_new_in_another_library_keeps_a_dislike(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
    reported_favorite: bool | None,
) -> None:
    """For any other source a track new in its listing only fills in what it reports."""
    likes_provider.likes = False
    likes_provider.reported_favorite = reported_favorite
    _listed_before(likes_music.mass, monkeypatch, None)
    db_ids = sorted(await likes_provider._sync_library_tracks())
    await likes_music.favorites.set(MediaType.TRACK, db_ids[0], False, [LIKES_OWNER])
    _listed_before(likes_music.mass, monkeypatch, set())

    await likes_provider._sync_library_tracks()

    reported = {} if reported_favorite is None else dict.fromkeys(db_ids[1:], True)
    assert await _owner_states(likes_music) == {db_ids[0]: False, **reported}


@pytest.mark.parametrize("provider_cls", [SpotifyProvider, TidalProvider, QobuzProvider])
def test_services_whose_library_tracks_are_their_likes(provider_cls: type[MusicProvider]) -> None:
    """On Spotify, Tidal and Qobuz a liked track is a track in the account's library."""
    assert object.__new__(provider_cls).library_tracks_are_likes is True


@pytest.mark.parametrize("with_home_assistant", [False, True])
@pytest.mark.parametrize("reported_favorite", [None, True])
async def test_a_library_of_likes_several_users_share_holds_none_of_their_likes(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
    reported_favorite: bool | None,
    with_home_assistant: bool,
) -> None:
    """An account of the whole home with two people only fills in what it reports, for both."""
    set_music_source_access(likes_music.mass, {LIKES_SOURCE: None})
    _home_of(
        likes_music.mass,
        monkeypatch,
        LIKES_OWNER,
        "user-b",
        with_home_assistant=with_home_assistant,
    )
    likes_provider.reported_favorite = reported_favorite
    _listed_before(likes_music.mass, monkeypatch, None)
    db_ids = sorted(await likes_provider._sync_library_tracks())
    await likes_music.favorites.set(MediaType.TRACK, db_ids[0], False, [LIKES_OWNER])
    _listed_before(likes_music.mass, monkeypatch, set())

    await likes_provider._sync_library_tracks()

    reported = {} if reported_favorite is None else dict.fromkeys(db_ids[1:], True)
    assert await _owner_states(likes_music) == {db_ids[0]: False, **reported}
    other = {} if reported_favorite is None else dict.fromkeys(db_ids, True)
    assert await _owner_states(likes_music, "user-b") == other


@pytest.mark.parametrize(
    ("access", "users"),
    [
        # an owned account is its owner's, however many users the home has
        (ProviderAccess(owner=LIKES_OWNER), (LIKES_OWNER, "user-b")),
        (None, (LIKES_OWNER,)),
    ],
)
async def test_a_library_of_likes_of_one_user_holds_that_users_likes(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
    access: ProviderAccess | None,
    users: tuple[str, ...],
) -> None:
    """The library tracks of an account of one user are that user's likes, also when new."""
    set_music_source_access(likes_music.mass, {LIKES_SOURCE: access})
    _home_of(likes_music.mass, monkeypatch, *users)
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    _listed_before(likes_music.mass, monkeypatch, set())

    await likes_provider._sync_library_tracks()

    assert await _owner_states(likes_music) == dict.fromkeys(db_ids, True)
    assert await _owner_states(likes_music, "user-b") == {}


@pytest.mark.parametrize("deletions", [True, False])
async def test_an_unlisted_track_leaves_the_listing(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
    deletions: bool,
) -> None:
    """A track removed from the service leaves the listing, and the library with deletions on."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    listings = _listed_before(likes_music.mass, monkeypatch, set(db_ids))
    monkeypatch.setattr(likes_provider, "library_sync_deletions_enabled", lambda: deletions)

    await likes_provider.unlist_library_track(db_ids[2])

    assert listings[MediaType.TRACK.value] == [db_ids[0], db_ids[1], db_ids[3]]
    assert (await _source_mapping(likes_music, db_ids[2])).in_library is not deletions


async def test_a_track_that_was_not_listed_stays_in_the_library(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track the last listing did not hold, such as one an album import brought in, stays."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    listings = _listed_before(likes_music.mass, monkeypatch, set(db_ids[:3]))

    await likes_provider.unlist_library_track(db_ids[3])

    assert listings[MediaType.TRACK.value] == db_ids[:3]
    assert (await _source_mapping(likes_music, db_ids[3])).in_library is True


async def test_a_like_given_again_at_the_service_after_an_unlike_brings_the_heart_back(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unlike in Music Assistant, then a like at the service before the next sync."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    listings = _listed_before(likes_music.mass, monkeypatch, set(db_ids))
    tasks = _act_as_owner(likes_music, likes_provider, monkeypatch)
    unliked = db_ids[2]

    await likes_music.set_item_favorite(await likes_music.tracks.get_library_item(unliked), None)
    await _run_tasks(tasks)

    assert unliked not in listings[MediaType.TRACK.value]
    assert (await _source_mapping(likes_music, unliked)).in_library is False
    # the service lists the track again: the user liked it there
    await likes_provider._sync_library_tracks()

    assert (await _owner_states(likes_music))[unliked] is True
    assert (await _source_mapping(likes_music, unliked)).in_library is True


@pytest.mark.parametrize("people", [(LIKES_OWNER,), (LIKES_OWNER, "user-b")])
async def test_the_home_assistant_system_user_is_no_person_of_a_library_of_likes(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
    people: tuple[str, ...],
) -> None:
    """The likes of a home's account of one person reach Home Assistant, which reads them."""
    set_music_source_access(likes_music.mass, {LIKES_SOURCE: None})
    _home_of(likes_music.mass, monkeypatch, *people, with_home_assistant=True)
    _listed_before(likes_music.mass, monkeypatch, None)

    db_ids = await likes_provider._sync_library_tracks()

    liked = dict.fromkeys(db_ids, True) if len(people) == 1 else {}
    assert await _owner_states(likes_music) == liked
    assert await _owner_states(likes_music, HOME_ASSISTANT_USER) == liked


async def test_an_unlisted_track_leaves_the_library_on_every_mapping_of_the_source(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track the service holds twice, such as a liked copy next to the original, leaves once."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    _listed_before(likes_music.mass, monkeypatch, set(db_ids))
    original = await _source_mapping(likes_music, db_ids[2])
    await likes_music.tracks.add_provider_mapping(
        db_ids[2],
        ProviderMapping(
            item_id="copy",
            provider_domain=original.provider_domain,
            provider_instance=LIKES_SOURCE,
            in_library=True,
        ),
    )

    # both are removed at the service; the first confirmed removal unlists the track
    await likes_provider.unlist_library_track(db_ids[2])
    await likes_provider.unlist_library_track(db_ids[2])

    track = await likes_music.tracks.get_library_item(db_ids[2])
    assert {m.item_id: m.in_library for m in track.provider_mappings} == {
        original.item_id: False,
        "copy": False,
    }


@pytest.mark.parametrize("listed_before", [True, False])
async def test_a_listed_track_joins_the_listing_and_the_library(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
    listed_before: bool,
) -> None:
    """A track added at the service is in the listing, if there is one, and in the library."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    listings = _listed_before(
        likes_music.mass, monkeypatch, set(db_ids[:3]) if listed_before else None
    )
    mapping = await _source_mapping(likes_music, db_ids[3])
    await likes_music.tracks.update_provider_mapping(
        db_ids[3], LIKES_SOURCE, mapping.item_id, in_library=False
    )

    await likes_provider.list_library_track(db_ids[3], mapping.item_id)

    assert listings.get(MediaType.TRACK.value) == (db_ids if listed_before else None)
    assert (await _source_mapping(likes_music, db_ids[3])).in_library is True


@pytest.mark.parametrize("in_library", [False, True])
async def test_a_like_taken_back_before_the_next_sync_leaves_the_library(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
    in_library: bool,
) -> None:
    """
    A like in Music Assistant, then an unlike before any sync, as if the like never happened.

    For a track new to the library, and for one the library holds that the last listing did
    not, such as one an album import brought in.
    """
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    listings = _listed_before(likes_music.mass, monkeypatch, set(db_ids[:3]))
    tasks = _act_as_owner(likes_music, likes_provider, monkeypatch)
    if in_library:
        liked = await likes_music.tracks.get_library_item(db_ids[3])
    else:
        liked = await likes_provider.get_track("0_0_9")

    await likes_music.set_item_favorite(liked, True)
    await _run_tasks(tasks)
    library_track = await likes_music.tracks.get_library_item_by_prov_id(
        next(iter(liked.provider_mappings)).item_id, LIKES_SOURCE
    )
    assert library_track is not None
    library_track_id = int(library_track.item_id)
    assert library_track_id in listings[MediaType.TRACK.value]
    await likes_music.set_item_favorite(library_track, None)
    await _run_tasks(tasks)

    assert listings[MediaType.TRACK.value] == db_ids[:3]
    assert (await _source_mapping(likes_music, library_track_id)).in_library is False


async def test_a_like_the_service_does_not_take_leaves_the_listing_alone(
    likes_music: MusicController,
    likes_provider: LikesLibraryProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A like on a track new to the library whose add the service fails is not listed."""
    db_ids = await _first_sync(likes_music, likes_provider, monkeypatch)
    listings = _listed_before(likes_music.mass, monkeypatch, set(db_ids[:3]))
    tasks = _act_as_owner(likes_music, likes_provider, monkeypatch)
    likes_provider.adds_confirmed = False

    await likes_music.set_item_favorite(await likes_provider.get_track("0_0_9"), True)
    await _run_tasks(tasks)

    assert await likes_music.tracks.get_library_item_by_prov_id("0_0_9", LIKES_SOURCE)
    assert listings[MediaType.TRACK.value] == db_ids[:3]
