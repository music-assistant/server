"""Tests that Local files writes the album of a changed file once its sync's tracks are read."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest
from music_assistant_models.media_items import Album, Artist, ProviderMapping, Track, UniqueList

from music_assistant.mass import MusicAssistant
from music_assistant.providers.filesystem_local import LocalFileSystemProvider

FS_INSTANCE = "filesystem_local--test"
ALBUM_FOLDER = "Bert Kaempfert/Salute"
TRACK_FILE = f"{ALBUM_FOLDER}/26 Black Beauty.mp3"


def _mapping(item_id: str) -> ProviderMapping:
    """Build a mapping on the Local files instance."""
    return ProviderMapping(
        item_id=item_id, provider_domain="filesystem_local", provider_instance=FS_INSTANCE
    )


def _album(name: str, year: int | None = None) -> Album:
    """Build the album of the test folder as parsed from its files."""
    return Album(
        item_id=ALBUM_FOLDER,
        provider=FS_INSTANCE,
        name=name,
        year=year,
        artists=UniqueList(
            [
                Artist(
                    item_id="Bert Kaempfert",
                    provider=FS_INSTANCE,
                    name="Bert Kaempfert",
                    provider_mappings={_mapping("Bert Kaempfert")},
                )
            ]
        ),
        provider_mappings={_mapping(ALBUM_FOLDER)},
    )


def _track(album: Album) -> Track:
    """Build the track of the test file as parsed from its tags."""
    return Track(
        item_id=TRACK_FILE,
        provider=FS_INSTANCE,
        name="Black Beauty",
        artists=UniqueList(album.artists),
        album=album,
        provider_mappings={_mapping(TRACK_FILE)},
    )


def _provider(mass: MusicAssistant) -> LocalFileSystemProvider:
    """Build a Local files provider on the test instance, as at the start of a sync."""
    provider = LocalFileSystemProvider.__new__(LocalFileSystemProvider)
    provider.config = MagicMock()
    provider.config.instance_id = FS_INSTANCE
    provider.mass = mass
    provider.logger = logging.getLogger(__name__)
    provider._changed_albums = {}
    return provider


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a real database."""
    return music_mass


async def test_retagged_album_name_reaches_the_library_after_the_tracks(
    mass: MusicAssistant,
) -> None:
    """An album renamed in its file tags gets the new name once the sync has read the files."""
    await mass.music.tracks.add_item_to_library(_track(_album("Salute")))
    provider = _provider(mass)

    await provider._add_track_to_library(_track(_album("Salute (Deluxe)")), changed=True)
    db_album = await mass.music.albums.get_library_item_by_prov_id(ALBUM_FOLDER, FS_INSTANCE)
    assert db_album is not None
    assert db_album.name == "Salute"

    await provider._refresh_changed_albums()

    db_album = await mass.music.albums.get_library_item(db_album.item_id)
    assert db_album.name == "Salute (Deluxe)"


async def test_changed_album_nfo_reaches_the_library_and_keeps_other_folders(
    mass: MusicAssistant,
) -> None:
    """An album.nfo change reaches the album, which stays linked to its other folders."""
    await mass.music.tracks.add_item_to_library(_track(_album("Salute")))
    db_album = await mass.music.albums.get_library_item_by_prov_id(ALBUM_FOLDER, FS_INSTANCE)
    assert db_album is not None
    other_folder = _mapping("Compilations/Salute")
    await mass.music.albums.add_provider_mappings(db_album.item_id, [other_folder])
    provider = _provider(mass)

    # a changed album.nfo has the sync read a file of its album again as changed
    await provider._add_track_to_library(_track(_album("Salute", year=1961)), changed=True)
    await provider._refresh_changed_albums()

    db_album = await mass.music.albums.get_library_item(db_album.item_id)
    assert db_album.year == 1961
    assert other_folder in db_album.provider_mappings


async def test_failed_album_refresh_does_not_stop_the_others(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An album that fails to update is logged and the next changed album still gets written."""
    other_folder = "Bert Kaempfert/Swingin' Safari"
    other_album = _album("Swingin' Safari")
    other_album.item_id = other_folder
    other_album.provider_mappings = {_mapping(other_folder)}
    await mass.music.albums.add_item_to_library(other_album)
    await mass.music.tracks.add_item_to_library(_track(_album("Salute")))
    provider = _provider(mass)
    provider._changed_albums = {
        ALBUM_FOLDER: _album("Salute (Deluxe)"),
        other_folder: other_album,
    }
    other_album.year = 1962
    update_item_in_library = mass.music.albums.update_item_in_library

    async def fail_for_salute(item_id: str | int, update: Album, overwrite: bool = False) -> Album:
        if update.item_id == ALBUM_FOLDER:
            raise RuntimeError("database is locked")
        return await update_item_in_library(item_id, update, overwrite=overwrite)

    monkeypatch.setattr(mass.music.albums, "update_item_in_library", fail_for_salute)

    await provider._refresh_changed_albums()

    db_other = await mass.music.albums.get_library_item_by_prov_id(other_folder, FS_INSTANCE)
    assert db_other is not None
    assert db_other.year == 1962
