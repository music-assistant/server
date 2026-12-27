"""Play counts on full album, artist and playlist library items."""

from __future__ import annotations

import pytest

from music_assistant.mass import MusicAssistant
from music_assistant_models.media_items import Artist, ProviderMapping

from music_assistant.constants import (
    DB_TABLE_ALBUMS,
    DB_TABLE_ARTISTS,
    DB_TABLE_PLAYLISTS,
)
from tests.controllers.music.helpers import create_album

if False:  # TYPE_CHECKING without importing at runtime in minimal contexts
    pass


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance: these tests only touch the library."""
    return music_mass


def _create_artist() -> Artist:
    """Return an artist as a music provider would deliver it."""
    return Artist(
        item_id="pc-art",
        provider="spotify_1",
        name="Play Count Artist Probe",
        provider_mappings={
            ProviderMapping(
                item_id="pc-art",
                provider_domain="spotify",
                provider_instance="spotify_1",
            )
        },
    )


async def test_library_album_reports_its_stored_play_count(mass) -> None:
    """The counter the library maintains for sorting is reported on the album."""
    created = await mass.music.albums.add_item_to_library(create_album("spotify_1", "pc-alb"))
    await mass.music.database.execute_write(
        f"UPDATE {DB_TABLE_ALBUMS} SET play_count = 9 WHERE item_id = :item_id",
        {"item_id": int(created.item_id)},
    )

    fetched = await mass.music.albums.get_library_item(created.item_id)

    assert fetched.play_count == 9


async def test_library_artist_reports_its_stored_play_count(mass) -> None:
    """The counter the library maintains for sorting is reported on the artist."""
    created = await mass.music.artists.add_item_to_library(_create_artist())
    await mass.music.database.execute_write(
        f"UPDATE {DB_TABLE_ARTISTS} SET play_count = 9 WHERE item_id = :item_id",
        {"item_id": int(created.item_id)},
    )

    fetched = await mass.music.artists.get_library_item(created.item_id)

    assert fetched.play_count == 9


async def test_library_playlist_reports_its_stored_play_count(mass) -> None:
    """The counter the library maintains for sorting is reported on the playlist."""
    await mass.music.database.execute_write(
        f"INSERT INTO {DB_TABLE_PLAYLISTS} "
        "(item_id, name, sort_name, metadata, play_count, last_played, "
        "timestamp_added, timestamp_modified, search_name, search_sort_name, "
        "owner, is_editable, is_dynamic) "
        "VALUES (424242, 'Play Count Playlist Probe', 'play count playlist probe', "
        "'{}', 9, 0, 0, 0, 'play count playlist probe', "
        "'play count playlist probe', 'test', 1, 0)",
        {},
    )

    fetched = await mass.music.playlists.get_library_item(424242)

    assert fetched.play_count == 9
