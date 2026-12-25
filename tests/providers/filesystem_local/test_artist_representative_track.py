"""Tests for finding the file of a Local files artist to register its metadata files against."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.media_items import Album, Artist, ProviderMapping, Track, UniqueList

from music_assistant.mass import MusicAssistant
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.cue import make_cue_track_id

FS_INSTANCE = "filesystem_local--test"
STREAM_INSTANCE = "spotify--test"


def _mapping(
    item_id: str, instance: str = FS_INSTANCE, *, available: bool = True
) -> ProviderMapping:
    """Build an in-library mapping on the given provider instance, as a sync makes it."""
    domain = "spotify" if instance == STREAM_INSTANCE else "filesystem_local"
    return ProviderMapping(
        item_id=item_id,
        provider_domain=domain,
        provider_instance=instance,
        available=available,
        in_library=True,
    )


def _artist(name: str) -> Artist:
    """Build a Local files artist."""
    return Artist(item_id=name, provider=FS_INSTANCE, name=name, provider_mappings={_mapping(name)})


def _track(
    name: str,
    artist: Artist,
    mapping: ProviderMapping,
    album: Album | None = None,
) -> Track:
    """Build a track credited to the artist, optionally on an album."""
    return Track(
        item_id=mapping.item_id,
        provider=mapping.provider_instance,
        name=name,
        artists=UniqueList([artist]),
        album=album,
        provider_mappings={mapping},
    )


def _album(name: str, album_artist: Artist, instance: str = FS_INSTANCE) -> Album:
    """Build an album by the given album artist on the given provider instance."""
    return Album(
        item_id=name,
        provider=instance,
        name=name,
        artists=UniqueList([album_artist]),
        provider_mappings={_mapping(name, instance)},
    )


def _provider(mass: MusicAssistant) -> LocalFileSystemProvider:
    """Build a Local files provider on the given instance."""
    provider = LocalFileSystemProvider.__new__(LocalFileSystemProvider)
    provider.config = MagicMock()
    provider.config.instance_id = FS_INSTANCE
    provider.mass = mass
    provider.logger = logging.getLogger(__name__)
    return provider


async def _library_artist(mass: MusicAssistant, name: str) -> Artist:
    """Return the library artist added with the given name."""
    artist = await mass.music.artists.get_library_item_by_prov_id(name, FS_INSTANCE)
    assert artist is not None
    return artist


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a real database."""
    music_mass.cache.delete = AsyncMock()  # type: ignore[method-assign]
    return music_mass


async def test_picks_a_track_of_the_artist_on_this_provider(mass: MusicAssistant) -> None:
    """The artist's own file is found, not a file of another artist or another provider."""
    artist, other = _artist("Bruce"), _artist("Patti")
    await mass.music.tracks.add_item_to_library(_track("Other", other, _mapping("Patti/o.mp3")))
    await mass.music.tracks.add_item_to_library(
        _track("Streamed", artist, _mapping("sp-1", STREAM_INSTANCE))
    )
    await mass.music.tracks.add_item_to_library(_track("Born", artist, _mapping("Bruce/b.mp3")))

    result = await _provider(mass)._resolve_artist_representative_track(
        await _library_artist(mass, "Bruce")
    )

    assert result == "Bruce/b.mp3"


async def test_skips_a_track_whose_mapping_is_unavailable(mass: MusicAssistant) -> None:
    """A stale library row of a removed file is not a candidate."""
    artist = _artist("Bruce")
    await mass.music.tracks.add_item_to_library(
        _track("Gone", artist, _mapping("Bruce/gone.mp3", available=False))
    )
    await mass.music.tracks.add_item_to_library(_track("Born", artist, _mapping("Bruce/b.mp3")))

    result = await _provider(mass)._resolve_artist_representative_track(
        await _library_artist(mass, "Bruce")
    )

    assert result == "Bruce/b.mp3"


async def test_a_cue_track_resolves_to_its_cue_sheet(mass: MusicAssistant) -> None:
    """The synthetic id of a CUE track gives the path of its CUE sheet."""
    artist = _artist("Bruce")
    cue_mapping = _mapping(make_cue_track_id("Bruce/Album/album.cue", 3))
    await mass.music.tracks.add_item_to_library(_track("Cue", artist, cue_mapping))

    result = await _provider(mass)._resolve_artist_representative_track(
        await _library_artist(mass, "Bruce")
    )

    assert result == "Bruce/Album/album.cue"


async def test_album_only_artist_falls_back_to_a_track_of_its_album(
    mass: MusicAssistant,
) -> None:
    """An artist credited only as album artist gets a track of its album."""
    album_artist, track_artist = _artist("Bruce"), _artist("Patti")
    await mass.music.tracks.add_item_to_library(
        _track("Duet", track_artist, _mapping("Bruce/Album/d.mp3"), _album("Album", album_artist))
    )

    result = await _provider(mass)._resolve_artist_representative_track(
        await _library_artist(mass, "Bruce")
    )

    assert result == "Bruce/Album/d.mp3"


async def test_album_only_artist_skips_an_album_that_is_not_on_this_provider(
    mass: MusicAssistant,
) -> None:
    """A local file linked to a streaming-only album of the artist is not the artist's file."""
    album_artist, track_artist = _artist("Bruce"), _artist("Patti")
    streamed_album = _album("sp-album", album_artist, STREAM_INSTANCE)
    await mass.music.tracks.add_item_to_library(
        _track("Duet", track_artist, _mapping("Patti/d.mp3"), streamed_album)
    )

    result = await _provider(mass)._resolve_artist_representative_track(
        await _library_artist(mass, "Bruce")
    )

    assert result is None


async def test_artist_without_a_file_on_this_provider_gives_none(mass: MusicAssistant) -> None:
    """An artist that only has tracks on another provider has no file here."""
    await mass.music.tracks.add_item_to_library(
        _track("Streamed", _artist("Bruce"), _mapping("sp-1", STREAM_INSTANCE))
    )

    result = await _provider(mass)._resolve_artist_representative_track(
        await _library_artist(mass, "Bruce")
    )

    assert result is None
