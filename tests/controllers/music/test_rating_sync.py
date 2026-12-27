"""A library sync follows the rating an item has on its provider."""

from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import MediaType, ProviderFeature, ProviderType
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.provider import ProviderManifest

from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

DOMAIN = "plex"
INSTANCE = "plex--test"
MEDIA_TYPES = (MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK)


class _RatedLibrary(MusicProvider):
    """A music provider whose library holds one artist, album and track with the same rating."""

    def __init__(self, mass: MusicAssistant) -> None:
        manifest = ProviderManifest(
            type=ProviderType.MUSIC,
            domain=DOMAIN,
            name="Plex",
            description="Plex",
            codeowners=["@music-assistant"],
        )
        config = ProviderConfig(
            values={}, type=ProviderType.MUSIC, domain=DOMAIN, instance_id=INSTANCE, name="Plex"
        )
        self.rating: float | None = None
        super().__init__(mass, manifest, config)
        self.available = True

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features of the stub."""
        return {
            ProviderFeature.LIBRARY_ARTISTS,
            ProviderFeature.LIBRARY_ALBUMS,
            ProviderFeature.LIBRARY_TRACKS,
        }

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Yield the artist in the provider's library."""
        artist = Artist(
            item_id="artist",
            provider=INSTANCE,
            name="Some Band",
            provider_mappings={_prov_mapping("artist")},
        )
        artist.metadata.rating = self.rating
        yield artist

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Yield the album in the provider's library."""
        album = Album(
            item_id="album",
            provider=INSTANCE,
            name="Some Album",
            artists=UniqueList([_artist_mapping()]),
            provider_mappings={_prov_mapping("album")},
        )
        album.metadata.rating = self.rating
        yield album

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Yield the track in the provider's library."""
        track = Track(
            item_id="track",
            provider=INSTANCE,
            name="Some Song",
            duration=200,
            artists=UniqueList([_artist_mapping()]),
            provider_mappings={_prov_mapping("track")},
        )
        track.metadata.rating = self.rating
        yield track


def _prov_mapping(item_id: str) -> ProviderMapping:
    """Return a mapping on the stub provider."""
    return ProviderMapping(item_id=item_id, provider_domain=DOMAIN, provider_instance=INSTANCE)


def _artist_mapping() -> ItemMapping:
    """Return a reference to the artist of the stub provider."""
    return ItemMapping(
        media_type=MediaType.ARTIST, item_id="artist", provider=INSTANCE, name="Some Band"
    )


async def _sync(mass: MusicAssistant, rating: float | None) -> None:
    """Run a sync of the stub provider, with its library items rated as given."""
    stub = mass.get_provider(INSTANCE, return_unavailable=True)
    assert isinstance(stub, _RatedLibrary)
    stub.rating = rating
    await set_global_cache_values({"available_providers": set(mass._providers)})
    for media_type in MEDIA_TYPES:
        await stub.sync_library(media_type)


async def _sync_without_update(mass: MusicAssistant, rating: float | None) -> None:
    """Run a sync of the stub provider that must leave its library items as they are."""
    with ExitStack() as stack:
        updates = [
            stack.enter_context(
                patch.object(mass.music.get_controller(media_type), "update_item_in_library")
            )
            for media_type in MEDIA_TYPES
        ]
        await _sync(mass, rating)
    for update in updates:
        update.assert_not_called()


async def _stored_ratings(mass: MusicAssistant) -> dict[MediaType, float | None]:
    """Return the rating the library holds for each item of the stub provider."""
    ratings: dict[MediaType, float | None] = {}
    for media_type in MEDIA_TYPES:
        controller = mass.music.get_controller(media_type)
        # each item of the stub has the name of its media type as its id
        item = await controller.get_library_item_by_prov_id(media_type.value, INSTANCE)
        assert item is not None
        ratings[media_type] = item.metadata.rating
    return ratings


@pytest.fixture
async def mass(music_mass_with_cache: MusicAssistant) -> MusicAssistant:
    """Return a library-only instance that holds the stub provider."""
    music_mass_with_cache._providers[INSTANCE] = _RatedLibrary(music_mass_with_cache)
    return music_mass_with_cache


@pytest.mark.parametrize(
    ("stored", "changed_to"),
    [(None, 4.0), (3.0, 4.5)],
    ids=["rated after the first sync", "rated otherwise"],
)
async def test_sync_stores_a_changed_rating(
    mass: MusicAssistant, stored: float | None, changed_to: float
) -> None:
    """A rating given or changed on the provider replaces the stored one."""
    await _sync(mass, stored)
    assert await _stored_ratings(mass) == dict.fromkeys(MEDIA_TYPES, stored)

    await _sync(mass, changed_to)

    assert await _stored_ratings(mass) == dict.fromkeys(MEDIA_TYPES, changed_to)


async def test_sync_keeps_a_rating_the_provider_no_longer_has(mass: MusicAssistant) -> None:
    """An item the provider holds no rating for keeps its stored rating."""
    await _sync(mass, 3.0)

    await _sync_without_update(mass, None)

    assert await _stored_ratings(mass) == dict.fromkeys(MEDIA_TYPES, 3.0)


@pytest.mark.parametrize("rating", [None, 3.0])
async def test_sync_writes_nothing_for_an_unchanged_rating(
    mass: MusicAssistant, rating: float | None
) -> None:
    """An item whose rating did not change is not updated."""
    await _sync(mass, rating)

    await _sync_without_update(mass, rating)
