"""Tests for the title, artist and track number of synced files whose tags leave them out."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from music_assistant.providers.filesystem_local.constants import CONF_FILE_NAMES_REREAD_DUE
from music_assistant.providers.filesystem_local.file_names import TrackFields
from music_assistant.providers.filesystem_local.missing_tags import AlbumTracks
from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    INSTANCE_ID,
    Library,
    _albums,
    _load_provider,
    _sync,
)
from tests.providers.filesystem_local.test_folder_release import _without_musicbrainz

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.helpers.tags import AudioTags
    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.filesystem_local import LocalFileSystemProvider
    from music_assistant.providers.filesystem_local.helpers import FileSystemItem


@pytest.fixture(name="library")
def library_fixture(tmp_path: Path) -> Library:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return Library(tmp_path)


async def _tracks(mass: MusicAssistant) -> dict[str, tuple[str, list[str], int]]:
    """
    Return the name, artist names and track number of each track in the library, by file.

    :param mass: The server that holds the library.
    """
    return {
        mapping.item_id: (
            track.name,
            [artist.name for artist in track.artists],
            track.track_number,
        )
        for track in await mass.music.tracks.library_items()
        for mapping in track.provider_mappings
    }


async def _artist_names(mass: MusicAssistant) -> set[str]:
    """
    Return the names of the artists in the library.

    :param mass: The server that holds the library.
    """
    return {artist.name for artist in await mass.music.artists.library_items()}


async def test_an_untagged_album_gets_titles_and_track_numbers(
    mass: MusicAssistant, library: Library
) -> None:
    """The names of an album's files give titles and track numbers, and no artist "01"."""
    for name in ("01 - Intro", "02 - Song", "03 - Outro"):
        library.add(f"Album/{name}.mp3", title="", album="Album")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _tracks(mass) == {
        "Album/01 - Intro.mp3": ("Intro", ["[unknown]"], 1),
        "Album/02 - Song.mp3": ("Song", ["[unknown]"], 2),
        "Album/03 - Outro.mp3": ("Outro", ["[unknown]"], 3),
    }
    assert await _albums(mass) == {"Album / Various Artists": ["Intro", "Outro", "Song"]}
    assert not {"01", "02", "03"} & await _artist_names(mass)


async def test_a_compilation_gets_the_artists_of_its_file_names(
    mass: MusicAssistant, library: Library
) -> None:
    """The artist in each numbered name counts, and makes the album a compilation."""
    for name in ("01 - Queen - Bohemian Rhapsody", "02 - ABBA - Waterloo", "03 - Slade - Cum On"):
        library.add(f"Hits/{name}.mp3", title="", album="Hits")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _tracks(mass) == {
        "Hits/01 - Queen - Bohemian Rhapsody.mp3": ("Bohemian Rhapsody", ["Queen"], 1),
        "Hits/02 - ABBA - Waterloo.mp3": ("Waterloo", ["ABBA"], 2),
        "Hits/03 - Slade - Cum On.mp3": ("Cum On", ["Slade"], 3),
    }
    assert list(await _albums(mass)) == ["Hits / Various Artists"]


async def test_the_artist_of_an_album_named_in_its_file_names(
    mass: MusicAssistant, library: Library
) -> None:
    """The one artist named in all file names of an album becomes its album artist."""
    for name in ("01 - Queen - Song A", "02 - Queen - Song B"):
        library.add(f"Hits/{name}.mp3", title="", album="Hits")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Queen": ["Song A", "Song B"]}


async def test_tagged_files_leave_the_names_of_untagged_ones_alone(
    mass: MusicAssistant, library: Library
) -> None:
    """Files with all their tags keep them, and do not count for the names of the others."""
    library.add("Mix/Bohemian Rhapsody.mp3", artist="Queen", album="Mix", track="5")
    library.add("Mix/Waterloo.mp3", artist="ABBA", album="Mix", track="6")
    library.add("Mix/01 - A.mp3", title="", album="Mix")
    library.add("Mix/02 - B.mp3", title="", album="Mix")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _tracks(mass) == {
        "Mix/Bohemian Rhapsody.mp3": ("Bohemian Rhapsody", ["Queen"], 5),
        "Mix/Waterloo.mp3": ("Waterloo", ["ABBA"], 6),
        "Mix/01 - A.mp3": ("A", ["[unknown]"], 1),
        "Mix/02 - B.mp3": ("B", ["[unknown]"], 2),
    }


async def test_a_name_fills_only_what_the_tags_leave_out(
    mass: MusicAssistant, library: Library
) -> None:
    """A file with a title tag but no artist tag takes only its artist from its name."""
    library.add("Queen - Other Name.mp3", title="Bohemian Rhapsody")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _tracks(mass) == {
        "Queen - Other Name.mp3": ("Bohemian Rhapsody", ["Queen"], 0),
    }


async def test_names_without_a_number_need_no_read_of_their_folder(
    mass: MusicAssistant, library: Library
) -> None:
    """A file whose name holds no number is named without the other files of its folder."""
    # with album and album artist tags, so neither the album nor its artist needs the folder
    library.add(
        "Singles/Queen - Bohemian Rhapsody.mp3",
        title="",
        album="A Night at the Opera",
        albumartist="Queen",
    )
    library.add(
        "Singles/Mr. Brightside.mp3",
        artist="The Killers",
        album="Hot Fuss",
        albumartist="The Killers",
    )
    provider = await _load_provider(mass, library)

    # MusicBrainz, which reads the folder of an album with gaps in its tags, is not loaded
    with _without_musicbrainz(mass), patch.object(AlbumTracks, "_read_folder") as read_folder:
        await _sync(provider, library)

    read_folder.assert_not_called()
    assert await _tracks(mass) == {
        "Singles/Queen - Bohemian Rhapsody.mp3": ("Bohemian Rhapsody", ["Queen"], 0),
        "Singles/Mr. Brightside.mp3": ("Mr. Brightside", ["The Killers"], 0),
    }


async def test_an_added_file_changes_what_the_names_of_its_folder_say(
    mass: MusicAssistant, library: Library
) -> None:
    """The files of a folder are read again when an added file changes what their names say."""
    # with album artist tags, so only the names decide which files are read again
    library.add("Hits/01 - Queen - Song A.mp3", title="", album="Hits", albumartist="Various")
    library.add("Hits/Other.mp3", artist="Slade", album="Hits", albumartist="Various", track="9")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    # one name alone has no other name that confirms it holds an artist
    assert (await _tracks(mass))["Hits/01 - Queen - Song A.mp3"] == (
        "Queen - Song A",
        ["[unknown]"],
        1,
    )

    library.add("Hits/02 - ABBA - Song B.mp3", title="", album="Hits", albumartist="Various")

    assert await _sync(provider, library) == ["01 - Queen - Song A.mp3", "02 - ABBA - Song B.mp3"]
    tracks = await _tracks(mass)
    assert tracks["Hits/01 - Queen - Song A.mp3"] == ("Song A", ["Queen"], 1)
    assert tracks["Hits/02 - ABBA - Song B.mp3"] == ("Song B", ["ABBA"], 2)


async def test_names_that_all_end_the_same_hold_no_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """A part that all names of a folder end with belongs to each title."""
    for name in ("01 - Song A - Live", "02 - Song B - Live"):
        library.add(f"Live/{name}.mp3", title="", album="Live", albumartist="Queen")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    tracks = await _tracks(mass)
    # the title is "Song A - Live", of which "Live" is the version
    assert tracks["Live/01 - Song A - Live.mp3"] == ("Song A", ["[unknown]"], 1)
    assert tracks["Live/02 - Song B - Live.mp3"] == ("Song B", ["[unknown]"], 2)
    assert not {"Song A", "Song B"} & await _artist_names(mass)


async def _named_as_before(
    _album_tracks: AlbumTracks, _item: FileSystemItem, tags: AudioTags
) -> TrackFields:
    """Return the fields of a file as an earlier version took them from its file name alone."""
    return TrackFields(tags.title, tags.artists, tags.disc, tags.track)


async def _library_of_an_earlier_version(
    mass: MusicAssistant, library: Library
) -> LocalFileSystemProvider:
    """
    Sync an untagged album and a tagged one, as an earlier version named them.

    :param mass: The server to load the source on.
    :param library: The folder of the source.
    """
    library.add("Album/01 - Intro.mp3", title="", album="Album")
    library.add("Album/02 - Song.mp3", title="", album="Album")
    library.add(
        "Queen/Hits/01 - Bohemian Rhapsody.mp3",
        title="Bohemian Rhapsody",
        artist="Queen",
        album="Hits",
        albumartist="Queen",
        track="1",
    )
    provider = await _load_provider(mass, library)
    with patch.object(AlbumTracks, "track_fields", new=_named_as_before):
        await _sync(provider, library)
    assert (await _tracks(mass))["Album/01 - Intro.mp3"] == ("Intro", ["01"], 1)
    return provider


async def test_tracks_named_by_an_earlier_version_are_read_again_once(
    mass: MusicAssistant, library: Library
) -> None:
    """The first sync after the update reads the files named from their file name again."""
    provider = await _library_of_an_earlier_version(mass, library)
    intro = await mass.music.tracks.get_library_item_by_prov_id("Album/01 - Intro.mp3", INSTANCE_ID)
    assert intro is not None
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_FILE_NAMES_REREAD_DUE, True)

    assert await _sync(provider, library) == ["01 - Intro.mp3", "02 - Song.mp3"]

    tracks = await _tracks(mass)
    assert tracks["Album/01 - Intro.mp3"] == ("Intro", ["[unknown]"], 1)
    assert tracks["Album/02 - Song.mp3"] == ("Song", ["[unknown]"], 2)
    # the track is updated in place, and the artists made of track numbers are gone
    updated = await mass.music.tracks.get_library_item_by_prov_id(
        "Album/01 - Intro.mp3", INSTANCE_ID
    )
    assert updated is not None
    assert updated.item_id == intro.item_id
    assert not {"01", "02"} & await _artist_names(mass)
    assert not mass.config.get_raw_provider_config_value(
        INSTANCE_ID, CONF_FILE_NAMES_REREAD_DUE, False
    )
    assert await _sync(provider, library) == []


async def test_a_track_number_guessed_by_an_earlier_version_is_dropped(
    mass: MusicAssistant, library: Library
) -> None:
    """A number an earlier version read from a name that starts with one is not kept."""
    for name, artist in (
        ("50 Cent - In Da Club", "50 Cent"),
        ("Queen - Bohemian Rhapsody", "Queen"),
    ):
        library.add(
            f"Mix/{name}.mp3",
            title=name.partition(" - ")[2],
            artist=artist,
            album="Mix",
            albumartist="Various",
        )
    provider = await _load_provider(mass, library)
    with patch.object(AlbumTracks, "track_fields", new=_named_as_before):
        await _sync(provider, library)
    assert (await _tracks(mass))["Mix/50 Cent - In Da Club.mp3"] == ("In Da Club", ["50 Cent"], 50)
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_FILE_NAMES_REREAD_DUE, True)

    # the other file of the folder is read along, to judge the names together
    assert "50 Cent - In Da Club.mp3" in await _sync(provider, library)

    assert (await _tracks(mass))["Mix/50 Cent - In Da Club.mp3"] == ("In Da Club", ["50 Cent"], 0)
    assert await _sync(provider, library) == []


async def test_a_moved_folder_of_files_named_by_their_names_leaves_the_library(
    mass: MusicAssistant, library: Library
) -> None:
    """The tracks of a folder with gaps in their tags leave the library when it is moved away."""
    library.add("Album/01 - Song A.mp3", title="", artist="Queen", album="Album")
    library.add("Album/02 - Song B.mp3", title="", artist="Queen", album="Album")
    # without an album tag, so the folder is also checked for the album it gives
    library.add("Album/03 - Song C.mp3", title="", artist="Queen")
    # a scan that finds no files at all removes nothing
    library.add("Other/Song.mp3", title="Song", artist="ABBA", album="Other", albumartist="ABBA")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert set(await _tracks(mass)) == {
        "Album/01 - Song A.mp3",
        "Album/02 - Song B.mp3",
        "Album/03 - Song C.mp3",
        "Other/Song.mp3",
    }

    # a leading underscore leaves a folder out of the sync
    (library.root / "Album").rename(library.root / "_Album")

    await _sync(provider, library)
    assert set(await _tracks(mass)) == {"Other/Song.mp3"}


async def test_a_moved_folder_leaves_the_library_after_an_earlier_removal(
    mass: MusicAssistant, library: Library
) -> None:
    """A moved folder leaves the library when its last read still holds a file removed since."""
    library.add("Album/01.mp3", title="A", artist="Queen", album="Album", albumartist="Queen")
    # without an album artist tag, so its album is read again when the folder changes
    library.add("Album/02.mp3", title="B", artist="Queen", album="Album", track="2")
    library.add("Other/Song.mp3", title="Song", artist="ABBA", album="Other", albumartist="ABBA")
    provider = await _load_provider(mass, library)
    # MusicBrainz would read the folder again after the removal
    with _without_musicbrainz(mass):
        await _sync(provider, library)
        library.remove("Album/02.mp3")
        await _sync(provider, library)
        (library.root / "Album").rename(library.root / "_Album")
        await _sync(provider, library)

    assert set(await _tracks(mass)) == {"Other/Song.mp3"}
