"""Tests of the hook through which a provider replaces a library track it changed."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ProviderType

from music_assistant.constants import CONF_LOG_LEVEL, DB_TABLE_ALBUM_TRACKS
from music_assistant.controllers.music import MusicController
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.test import (
    CONF_KEY_NUM_ALBUMS,
    CONF_KEY_NUM_ARTISTS,
    CONF_KEY_NUM_TRACKS,
)
from music_assistant.providers.test import TestProvider as FakeMusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.enums import MediaType
    from music_assistant_models.media_items import Track

    from music_assistant.controllers.music.media.base import TrackSyncDetails
    from music_assistant.mass import MusicAssistant


@pytest.fixture(autouse=True)
def strict_sync_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test when the sync loop swallows a per-item failure."""

    def _raise(
        self: MusicProvider, media_type: MediaType, item_ref: str | None, err: Exception
    ) -> None:
        del self, media_type
        raise AssertionError(f"sync swallowed a failure for {item_ref}: {err!r}")

    monkeypatch.setattr(MusicProvider, "_handle_sync_item_failure", _raise)


@pytest.fixture
async def music(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicController]:
    """Return a music controller with initialized database on the minimal mass instance."""
    mass_minimal.metadata = MagicMock()
    mass_minimal.metadata.invalidate_image_cache = AsyncMock()
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    await controller._setup_database()
    yield controller
    if controller._database:
        await controller._database.close()


@pytest.fixture
def provider(mass_minimal: MusicAssistant) -> FakeMusicProvider:
    """Return a fake music provider with one track whose mapping carries a version."""
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "test"
    config = MagicMock()
    config.instance_id = "test--1"
    config.domain = "test"
    values = {
        CONF_KEY_NUM_ARTISTS: 1,
        CONF_KEY_NUM_ALBUMS: 1,
        CONF_KEY_NUM_TRACKS: 1,
        CONF_LOG_LEVEL: "GLOBAL",
    }
    config.get_value.side_effect = lambda key, default=None: values.get(key, default)
    return FakeMusicProvider(mass_minimal, manifest, config)


def _list_version(provider: FakeMusicProvider, version: str) -> None:
    """
    Make the provider list its tracks with a version in the details of their mappings.

    :param provider: The fake provider.
    :param version: The version to list.
    """
    get_track = FakeMusicProvider.get_track

    async def versioned_track(prov_track_id: str) -> Track:
        track = await get_track(provider, prov_track_id)
        for mapping in track.provider_mappings:
            mapping.details = version
        return track

    provider.get_track = versioned_track  # type: ignore[method-assign]


@pytest.mark.usefixtures("music")
async def test_the_hook_sees_the_stored_details(
    provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook gets the stored track with the details of its mappings, and the listed one."""
    _list_version(provider, "v1")
    await provider._sync_library_tracks()
    seen: list[tuple[set[str | None], set[str | None]]] = []

    async def replace(sync_details: TrackSyncDetails, prov_track: Track) -> bool:
        seen.append(
            (
                {mapping.details for mapping in sync_details.provider_mappings},
                {mapping.details for mapping in prov_track.provider_mappings},
            )
        )
        return False

    monkeypatch.setattr(provider, "_replace_changed_track", replace)
    _list_version(provider, "v2")
    await provider._sync_library_tracks()

    assert seen == [({"v1"}, {"v2"})]


async def test_a_replaced_track_is_left_to_the_hook(
    music: MusicController, provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the hook replaced the track, the sync does not also update it."""
    (track_id,) = await provider._sync_library_tracks()
    # a missing album link would otherwise make the sync update the track
    await music.database.delete(DB_TABLE_ALBUM_TRACKS, {"track_id": track_id})
    monkeypatch.setattr(provider, "_replace_changed_track", AsyncMock(return_value=True))
    updates = AsyncMock(wraps=music.tracks.update_item_in_library)
    monkeypatch.setattr(music.tracks, "update_item_in_library", updates)

    assert await provider._sync_library_tracks() == {track_id}

    updates.assert_not_awaited()


async def test_a_track_written_over_by_the_hook_stays_in_the_library(
    music: MusicController, provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider that overwrites the stored track, as documented, keeps it in the library."""
    (track_id,) = await provider._sync_library_tracks()

    async def replace(sync_details: TrackSyncDetails, prov_track: Track) -> bool:
        await music.tracks.update_item_in_library(sync_details.item_id, prov_track, overwrite=True)
        return True

    monkeypatch.setattr(provider, "_replace_changed_track", replace)
    await provider._sync_library_tracks()

    track = await music.tracks.get_library_item(track_id)
    assert [mapping.in_library for mapping in track.provider_mappings] == [True]


async def test_by_default_the_sync_merges_as_before(
    music: MusicController, provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an override, a track whose version changed is not rewritten."""
    _list_version(provider, "v1")
    await provider._sync_library_tracks()
    updates = AsyncMock(wraps=music.tracks.update_item_in_library)
    monkeypatch.setattr(music.tracks, "update_item_in_library", updates)
    _list_version(provider, "v2")

    await provider._sync_library_tracks()

    updates.assert_not_awaited()
