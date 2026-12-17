"""Tests for the album and artist a synced file without those tags takes from its folder."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from music_assistant.providers.filesystem_local.constants import CONF_FOLDER_NAMES_REREAD_DUE
from music_assistant.providers.filesystem_local.missing_tags import AlbumTracks
from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    INSTANCE_ID,
    PARSE_TAGS_TARGET,
    Library,
    _albums,
    _load_provider,
    _sync,
)

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.filesystem_local import LocalFileSystemProvider


@pytest.fixture(name="library")
def library_fixture(tmp_path: Path) -> Library:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return Library(tmp_path)


async def _track(mass: MusicAssistant, path: str) -> tuple[str | None, list[str], int]:
    """
    Return the album ids, artist names and track number of the library track of a file.

    :param mass: The server that holds the library.
    :param path: The path of the file in the folder of the source.
    """
    track = await mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID)
    assert track is not None
    album_ids = None
    if track.album:
        album = await mass.music.albums.get_library_item(track.album.item_id)
        # one library album can hold several albums of the source with the same name and artist
        album_ids = ", ".join(sorted(mapping.item_id for mapping in album.provider_mappings))
    return album_ids, [artist.name for artist in track.artists], track.track_number


async def _half_tagged_album(mass: MusicAssistant, library: Library) -> LocalFileSystemProvider:
    """
    Sync an album folder of Queen with two tagged files and one without tags.

    :param mass: The server to load the source on.
    :param library: The folder of the source.
    """
    for number in (1, 2):
        library.add(
            f"Queen/Greatest Hits/{number}.mp3",
            artist="Queen",
            album="Greatest Hits",
            track=str(number),
        )
    library.add("Queen/Greatest Hits/03 - Bonus.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    return provider


async def test_a_file_without_tags_joins_the_album_of_its_folder(
    mass: MusicAssistant, library: Library
) -> None:
    """A file without album and artist tags takes both from the tagged files of its folder."""
    await _half_tagged_album(mass, library)

    assert await _albums(mass) == {"Greatest Hits / Queen": ["1", "2", "Bonus"]}
    assert await _track(mass, "Queen/Greatest Hits/03 - Bonus.mp3") == (
        "Queen/Greatest Hits",
        ["Queen"],
        3,
    )


async def test_a_file_in_a_disc_folder_joins_the_album(
    mass: MusicAssistant, library: Library
) -> None:
    """The album of a disc folder is that of its parent folder, as for the tagged files."""
    library.add("Queen/Live/CD1/1.mp3", artist="Queen", album="Live", disc="1", track="1")
    library.add("Queen/Live/CD2/1.mp3", artist="Queen", album="Live", disc="2", track="1")
    library.add("Queen/Live/CD2/02 - Encore.mp3", title="")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Live / Queen": ["1", "1", "Encore"]}
    assert (await _track(mass, "Queen/Live/CD2/02 - Encore.mp3"))[:2] == ("Queen/Live", ["Queen"])


async def test_a_file_joins_a_self_titled_album(mass: MusicAssistant, library: Library) -> None:
    """A self-titled album keeps its own folder for a file without tags, not the artist folder."""
    library.add("Weezer/1994 - Weezer/1.mp3", artist="Weezer", album="Weezer", track="1")
    library.add("Weezer/1994 - Weezer/02 - Buddy Holly.mp3", title="")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _track(mass, "Weezer/1994 - Weezer/02 - Buddy Holly.mp3") == (
        "Weezer/1994 - Weezer",
        ["Weezer"],
        2,
    )


async def test_loose_singles_get_no_album(mass: MusicAssistant, library: Library) -> None:
    """Files of a folder whose files name no album stay without an album."""
    library.add("Singles/Queen - Bohemian Rhapsody.mp3", title="")
    library.add("Singles/Waterloo.mp3", artist="ABBA")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {}
    assert await _track(mass, "Singles/Waterloo.mp3") == (None, ["ABBA"], 0)


async def test_a_loose_single_reads_no_folder_outside_a_sync(
    mass: MusicAssistant, library: Library
) -> None:
    """Outside a sync, a file of a folder that gave no album at its last read reads no folder."""
    library.add("Singles/Waterloo.mp3", artist="ABBA")
    library.add("Singles/Mr. Brightside.mp3", artist="The Killers", album="Hot Fuss")
    library.add("Singles/Bohemian Rhapsody.mp3", artist="Queen", album="A Night at the Opera")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    with (
        patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=library.parse)),
        patch.object(AlbumTracks, "_read_folder") as read_folder,
    ):
        track = await provider.get_track("Singles/Waterloo.mp3")

    read_folder.assert_not_called()
    assert track.album is None


async def test_a_folder_of_two_albums_gives_no_album(
    mass: MusicAssistant, library: Library
) -> None:
    """A file stays without an album when the tagged files of its folder name two albums."""
    library.add("Queen/Greatest Hits/1.mp3", artist="Queen", album="Greatest Hits", track="1")
    library.add("Queen/Greatest Hits/2.mp3", artist="Queen", album="Innuendo", track="2")
    library.add("Queen/Greatest Hits/03 - Bonus.mp3", title="")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _track(mass, "Queen/Greatest Hits/03 - Bonus.mp3") == (None, ["[unknown]"], 0)


async def test_an_album_without_a_folder_gives_no_album(
    mass: MusicAssistant, library: Library
) -> None:
    """A file stays without an album when no folder is named after the album of its folder."""
    library.add("Queen/Downloads/1.mp3", artist="Queen", album="Greatest Hits")
    library.add("Queen/Downloads/02 - Bonus.mp3", title="")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Greatest Hits / Queen": ["1"]}
    assert await _track(mass, "Queen/Downloads/02 - Bonus.mp3") == (None, ["[unknown]"], 0)


async def test_the_artist_needs_a_folder_named_after_it(
    mass: MusicAssistant, library: Library
) -> None:
    """A file without an artist joins the album, but keeps no artist without an artist folder."""
    library.add("Greatest Hits/1.mp3", artist="Queen", album="Greatest Hits", track="1")
    library.add("Greatest Hits/02 - Bonus.mp3", title="")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _track(mass, "Greatest Hits/02 - Bonus.mp3") == (
        "Greatest Hits",
        ["[unknown]"],
        2,
    )


async def test_the_album_artist_tag_of_a_file_gives_its_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """A file without an artist tag takes its own album artist tag, in that artist's folder."""
    library.add("Queen/Greatest Hits/1.mp3", album="Greatest Hits", albumartist="Queen", track="1")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _track(mass, "Queen/Greatest Hits/1.mp3") == (
        "Queen/Greatest Hits",
        ["Queen"],
        1,
    )


async def test_a_file_that_joins_an_album_leaves_its_album_artist_alone(
    mass: MusicAssistant, library: Library
) -> None:
    """A file by another artist joins the album of its folder, which keeps its album artist."""
    for number in (1, 2):
        library.add(f"Queen/Jazz/{number}.mp3", artist="Queen", album="Jazz", track=str(number))
    library.add("Queen/Jazz/David Bowie - Guest.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {"Jazz / Queen": ["1", "2", "Guest"]}

    # a tagged file that changes has the file without tags read again too
    library.change("Queen/Jazz/1.mp3", title="One", artist="Queen", album="Jazz", track="1")
    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": ["2", "Guest", "One"]}
    assert (await _track(mass, "Queen/Jazz/David Bowie - Guest.mp3"))[:2] == (
        "Queen/Jazz",
        ["David Bowie"],
    )


async def test_a_file_on_a_taken_track_number_makes_no_album_of_its_own(
    mass: MusicAssistant, library: Library
) -> None:
    """A file by another artist on a track number of the album still joins that one album."""
    for number in (1, 2):
        library.add(f"Queen/Jazz/{number}.mp3", artist="Queen", album="Jazz", track=str(number))
    library.add("Queen/Jazz/01 - ABBA - Waterloo.mp3", title="")
    library.add("Queen/Jazz/02 - Slade - Run.mp3", title="")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": ["1", "2", "Run", "Waterloo"]}


async def test_a_compilation_gives_no_artist(mass: MusicAssistant, library: Library) -> None:
    """A file without an artist on a Various Artists album keeps no artist."""
    library.add("Various Artists/Hits/1.mp3", artist="ABBA", album="Hits", track="1")
    library.add("Various Artists/Hits/2.mp3", artist="Queen", album="Hits", track="2")
    library.add("Various Artists/Hits/03 - Bonus.mp3", title="")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Various Artists": ["1", "2", "Bonus"]}
    assert (await _track(mass, "Various Artists/Hits/03 - Bonus.mp3"))[1] == ["[unknown]"]


async def test_a_file_joins_the_album_when_a_tagged_file_is_added(
    mass: MusicAssistant, library: Library
) -> None:
    """A file without an album tag is read again when a tagged file joins its folder."""
    library.add("Queen/Greatest Hits/03 - Bonus.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {}

    library.add("Queen/Greatest Hits/1.mp3", artist="Queen", album="Greatest Hits", track="1")

    # the tags of the tagged file are read once more for the album of the other file
    assert await _sync(provider, library) == ["03 - Bonus.mp3", "1.mp3", "1.mp3"]
    assert await _albums(mass) == {"Greatest Hits / Queen": ["1", "Bonus"]}
    assert (await _track(mass, "Queen/Greatest Hits/03 - Bonus.mp3"))[1] == ["Queen"]
    assert await _sync(provider, library) == []


async def test_a_file_leaves_the_album_when_the_tagged_files_are_removed(
    mass: MusicAssistant, library: Library
) -> None:
    """A file without an album tag loses its album with the tagged files of its folder."""
    provider = await _half_tagged_album(mass, library)

    library.remove("Queen/Greatest Hits/1.mp3")
    library.remove("Queen/Greatest Hits/2.mp3")

    assert await _sync(provider, library) == ["03 - Bonus.mp3"]
    assert await _albums(mass) == {}
    assert await _track(mass, "Queen/Greatest Hits/03 - Bonus.mp3") == (None, ["[unknown]"], 0)


async def test_files_without_album_or_artist_are_read_again_once(
    mass: MusicAssistant, library: Library
) -> None:
    """The first sync after the update reads the files that may take their folder's album."""
    library.add("Singles/Waterloo.mp3", artist="ABBA")
    with patch.object(AlbumTracks, "album_file", new=AsyncMock(return_value=None)):
        provider = await _half_tagged_album(mass, library)
    assert await _track(mass, "Queen/Greatest Hits/03 - Bonus.mp3") == (None, ["[unknown]"], 0)
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_FOLDER_NAMES_REREAD_DUE, True)

    # the file is read again, and the tagged file whose album it takes
    assert await _sync(provider, library) == ["03 - Bonus.mp3", "1.mp3"]

    assert await _track(mass, "Queen/Greatest Hits/03 - Bonus.mp3") == (
        "Queen/Greatest Hits",
        ["Queen"],
        3,
    )
    assert not mass.config.get_raw_provider_config_value(
        INSTANCE_ID, CONF_FOLDER_NAMES_REREAD_DUE, False
    )
    assert await _sync(provider, library) == []
