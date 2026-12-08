"""Tests that the library sync keeps a provider's album and track images current."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ImageType, ProviderType
from music_assistant_models.media_items import MediaItemImage, ProviderMapping
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import CONF_LOG_LEVEL
from music_assistant.controllers.music import MusicController
from music_assistant.helpers.images import replace_provider_images
from music_assistant.helpers.json import serialize_to_json
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.test import (
    CONF_KEY_NUM_ALBUMS,
    CONF_KEY_NUM_ARTISTS,
    CONF_KEY_NUM_TRACKS,
)
from music_assistant.providers.test import TestProvider as FakeMusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

    from music_assistant_models.enums import MediaType
    from music_assistant_models.media_items import Album, Track

    from music_assistant.mass import MusicAssistant

INSTANCE_ID = "test--1"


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
    mass_minimal.metadata.mark_album_for_musicbrainz_link = AsyncMock()
    mass_minimal.metadata.invalidate_image_cache = AsyncMock()
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    await controller._setup_database()
    yield controller
    if controller._database:
        await controller._database.close()


@pytest.fixture
def provider(mass_minimal: MusicAssistant) -> FakeMusicProvider:
    """Return a fake music provider with a one-track library."""
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "test"
    config = MagicMock()
    config.instance_id = INSTANCE_ID
    config.domain = "test"
    values = {
        CONF_KEY_NUM_ARTISTS: 1,
        CONF_KEY_NUM_ALBUMS: 1,
        CONF_KEY_NUM_TRACKS: 1,
        CONF_LOG_LEVEL: "GLOBAL",
    }
    config.get_value.side_effect = lambda key, default=None: values.get(key, default)
    return FakeMusicProvider(mass_minimal, manifest, config)


def _image(
    path: str, provider: str = INSTANCE_ID, image_type: ImageType = ImageType.THUMB
) -> MediaItemImage:
    """Return an image of a provider."""
    return MediaItemImage(type=image_type, path=path, provider=provider)


async def _album(provider: FakeMusicProvider, item_id: str, cover: str) -> Album:
    """Return the provider's album under the given id, with the given cover."""
    album = await provider.get_album("0_0")
    album.item_id = item_id
    album.provider_mappings = {
        ProviderMapping(item_id=item_id, provider_domain="test", provider_instance=INSTANCE_ID)
    }
    album.metadata.images = UniqueList([_image(cover)])
    return album


async def _track(provider: FakeMusicProvider, cover: str) -> Track:
    """Return the provider's track with the given cover."""
    track = await provider.get_track("0_0_0")
    track.metadata.images = UniqueList([_image(cover)])
    return track


def _list(
    monkeypatch: pytest.MonkeyPatch, provider: FakeMusicProvider, method: str, item: object
) -> None:
    """Make the provider list only the given item from its library."""

    async def _items() -> AsyncGenerator[object]:
        yield item

    monkeypatch.setattr(provider, method, _items)


async def _set_images(music: MusicController, db_id: int, images: Iterable[MediaItemImage]) -> None:
    """Store the given images on a library album."""
    album = await music.albums.get_library_item(db_id)
    album.metadata.images = UniqueList(images)
    await music.database.update(
        "albums", {"item_id": db_id}, {"metadata": serialize_to_json(album.metadata)}
    )


async def test_album_with_new_id_shows_the_new_cover(
    music: MusicController, provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An album the provider lists under a new id and cover swaps the old cover in place."""
    _list(monkeypatch, provider, "get_library_albums", await _album(provider, "0_0", "al-old"))
    (db_id,) = await provider._sync_library_albums()
    await music.albums.replace_metadata(
        db_id, provider_images={"fanarttv": [_image("fan", "fanarttv")]}
    )

    _list(monkeypatch, provider, "get_library_albums", await _album(provider, "0_9", "al-new"))
    assert await provider._sync_library_albums() == {db_id}

    stored = await music.albums.get_library_item(db_id)
    assert stored.metadata.images == [_image("al-new"), _image("fan", "fanarttv")]


async def test_track_with_changed_cover_shows_the_new_cover(
    music: MusicController, provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track that keeps its id but gets a new cover from the provider shows the new cover."""
    _list(monkeypatch, provider, "get_library_tracks", await _track(provider, "al-old"))
    (db_id,) = await provider._sync_library_tracks()

    _list(monkeypatch, provider, "get_library_tracks", await _track(provider, "al-new"))
    await provider._sync_library_tracks()

    assert (await music.tracks.get_library_item(db_id)).metadata.images == [_image("al-new")]


async def test_album_holding_a_dead_cover_heals_on_the_next_sync(
    music: MusicController, provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An album that kept a dead cover in front of the current one is repaired by a sync."""
    _list(monkeypatch, provider, "get_library_albums", await _album(provider, "0_9", "al-new"))
    (db_id,) = await provider._sync_library_albums()
    own_fanart = _image("own-fan", image_type=ImageType.FANART)
    await _set_images(
        music,
        db_id,
        [_image("al-old"), _image("other", "fanarttv"), own_fanart, _image("al-new")],
    )

    await provider._sync_library_albums()

    stored = await music.albums.get_library_item(db_id)
    # images of other providers, and image types the provider does not list, stay
    assert stored.metadata.images == [_image("al-new"), _image("other", "fanarttv"), own_fanart]


async def test_unchanged_images_are_not_rewritten(
    music: MusicController, provider: FakeMusicProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync that lists the stored images again writes nothing."""
    _list(monkeypatch, provider, "get_library_albums", await _album(provider, "0_0", "al-1"))
    await provider._sync_library_albums()
    replace = AsyncMock(wraps=music.albums.replace_provider_images)
    monkeypatch.setattr(music.albums, "replace_provider_images", replace)

    await provider._sync_library_albums()

    replace.assert_not_awaited()


def test_replace_provider_images_without_new_images_keeps_everything() -> None:
    """A provider that lists no images does not remove its stored ones."""
    assert replace_provider_images([_image("al-1")], (INSTANCE_ID,), []) is None
