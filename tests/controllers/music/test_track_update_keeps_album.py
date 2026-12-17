"""Tests that a track update links its album but never writes over a library album."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import ExternalID

from music_assistant.constants import DB_TABLE_ALBUM_TRACKS

from .helpers import create_album, create_track

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

BARCODE = "0602537351169"
RELEASE_MBID = "3f2e3b5e-6b8f-4f5c-9a8e-1d2c3b4a5f60"


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance: these tests only touch the library."""
    return music_mass


async def _linked_album_ids(mass: MusicAssistant, track_id: str | int) -> set[int]:
    """Return the library ids of the albums the library track is linked to."""
    rows = await mass.music.database.get_rows(DB_TABLE_ALBUM_TRACKS, {"track_id": int(track_id)})
    return {int(row["album_id"]) for row in rows}


async def test_track_overwrite_keeps_the_library_album(mass: MusicAssistant) -> None:
    """A track refreshed with a bare copy of its album leaves the library album as it was."""
    album = create_album(
        "spotify_1",
        "album1",
        name="Hunting High and Low",
        external_ids={(ExternalID.BARCODE, BARCODE), (ExternalID.MB_ALBUM, RELEASE_MBID)},
    )
    track = create_track("spotify_1", "track1")
    track.album = album
    db_track = await mass.music.tracks.add_item_to_library(track)
    db_album = await mass.music.albums.get_library_item_by_prov_id("album1", "spotify_1")
    assert db_album is not None

    # a provider's track payload carries a short copy of its album, without its ids
    update = create_track("spotify_1", "track1")
    update.album = create_album(
        "spotify_1", "album1", name="Hunting High and Low (Remastered)", artist_name="a-ha!"
    )
    await mass.music.tracks.update_item_in_library(db_track.item_id, update, overwrite=True)

    stored = await mass.music.albums.get_library_item(db_album.item_id)
    assert stored.name == "Hunting High and Low"
    assert stored.external_ids == db_album.external_ids
    assert [x.item_id for x in stored.artists] == [x.item_id for x in db_album.artists]
    assert await _linked_album_ids(mass, db_track.item_id) == {int(db_album.item_id)}


async def test_track_overwrite_links_a_new_album(mass: MusicAssistant) -> None:
    """A track the provider moved to another album is linked to that album."""
    track = create_track("spotify_1", "track1")
    track.album = create_album("spotify_1", "album1")
    db_track = await mass.music.tracks.add_item_to_library(track)

    update = create_track("spotify_1", "track1")
    update.album = create_album("spotify_1", "album2", name="Another Album")
    await mass.music.tracks.update_item_in_library(db_track.item_id, update, overwrite=True)

    new_album = await mass.music.albums.get_library_item_by_prov_id("album2", "spotify_1")
    assert new_album is not None
    assert new_album.name == "Another Album"
    assert int(new_album.item_id) in await _linked_album_ids(mass, db_track.item_id)
