"""Tests for the album artist of tracks without that tag, worked out from the album's own tracks."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import MediaType

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.helpers.tags import AudioTags
from music_assistant.mass import MusicAssistant
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import (
    CONF_REREAD_ALL_FILES_DUE,
    CONF_VARIOUS_ARTISTS_REREAD_DUE,
)

INSTANCE_ID = "filesystem_local--music"
PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"


class Library:
    """A folder of dummy audio files whose tags the test decides."""

    def __init__(self, root: Path) -> None:
        """
        Initialize an empty library.

        :param root: The folder of the source.
        """
        self.root = root
        self.tags: dict[str, dict[str, str]] = {}
        self.durations: dict[str, float] = {}

    def add(self, path: str, **tags: str) -> None:
        """
        Add a file with the given tags.

        :param path: The path of the file in the folder of the source.
        :param tags: The tags of the file.
        """
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"dummy audio")
        self.tags[str(file)] = tags

    def change(self, path: str, **tags: str) -> None:
        """
        Give a file other tags, as a change on disk.

        :param path: The path of the file in the folder of the source.
        :param tags: The new tags of the file.
        """
        file = self.root / path
        self.tags[str(file)] = tags
        # the checksum of a file is its modification time in seconds
        modified = file.stat().st_mtime + 10
        os.utime(file, (modified, modified))

    def replace(self, path: str, duration: float, **tags: str) -> None:
        """
        Put another audio file in the place of a file.

        :param path: The path of the file in the folder of the source.
        :param duration: The length of the new file in seconds.
        :param tags: The tags of the new file.
        """
        self.durations[str(self.root / path)] = duration
        self.change(path, **tags)

    def remove(self, path: str) -> None:
        """
        Remove a file.

        :param path: The path of the file in the folder of the source.
        """
        file = self.root / path
        file.unlink()
        del self.tags[str(file)]

    async def parse(self, path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
        """
        Return the tags of a file, as the tag reader does.

        :param path: The absolute path of the file.
        """
        return AudioTags(
            raw={},
            sample_rate=44100,
            channels=2,
            bits_per_sample=16,
            format="mp3",
            bit_rate=128,
            duration=self.durations.get(path, 180.0),
            tags={"title": Path(path).stem, **self.tags[path]},
            has_cover_image=False,
            filename=Path(path).name,
        )


@pytest.fixture
def library(tmp_path: Path) -> Library:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return Library(tmp_path)


async def _load_provider(
    mass: MusicAssistant, library: Library, values: dict[str, Any] | None = None
) -> LocalFileSystemProvider:
    """
    Load a Local files music source on the folder of the library.

    :param mass: The server to load the source on.
    :param library: The folder of the source.
    :param values: The stored values of the source.
    """
    mass.config.set(
        f"{CONF_PROVIDERS}/{INSTANCE_ID}",
        {
            "type": "music",
            "domain": "filesystem_local",
            "instance_id": INSTANCE_ID,
            "enabled": True,
            "values": values or {},
            "setup_data": {"path": mass.config.encrypt_string(str(library.root))},
        },
    )
    await mass.load_provider(INSTANCE_ID)
    return cast("LocalFileSystemProvider", mass.get_provider(INSTANCE_ID))


async def _sync(provider: LocalFileSystemProvider, library: Library) -> list[str]:
    """
    Run a library sync of the source and return the files whose tags it read.

    :param provider: The source to sync.
    :param library: The folder of the source.
    """
    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=library.parse)) as parse_tags:
        await provider.sync_library(MediaType.TRACK)
    return sorted(Path(call.args[0]).name for call in parse_tags.await_args_list)


async def _albums(mass: MusicAssistant) -> dict[str, list[str]]:
    """
    Return the artist names of each album in the library, by album name and artists.

    :param mass: The server that holds the library.
    """
    return {
        f"{album.name} / {', '.join(artist.name for artist in album.artists)}": sorted(
            track.name for track in await mass.music.albums.get_library_album_tracks(album.item_id)
        )
        for album in await mass.music.albums.library_items()
    }


async def test_a_single_artist_album_gets_its_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """An album whose tracks all have the same artist gets that artist as album artist."""
    for number in (1, 2, 3):
        library.add(f"Queen/Greatest Hits/{number}.mp3", artist="Queen", album="Greatest Hits")
    provider = await _load_provider(mass, library)

    assert await _sync(provider, library) == ["1.mp3", "2.mp3", "3.mp3"]

    assert await _albums(mass) == {"Greatest Hits / Queen": ["1", "2", "3"]}


async def test_a_duet_keeps_the_album_with_its_main_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """A track that starts with the album's artist keeps that artist for the album."""
    library.add("Greatest Hits/1.mp3", artist="Queen", album="Greatest Hits", track="1")
    library.add(
        "Greatest Hits/2.mp3", artist="Queen & David Bowie", album="Greatest Hits", track="2"
    )
    library.add("Greatest Hits/3.mp3", artist="Queen", album="Greatest Hits", track="3")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Greatest Hits / Queen": ["1", "2", "3"]}
    duet = await mass.music.tracks.get_library_item_by_prov_id("Greatest Hits/2.mp3", INSTANCE_ID)
    assert duet is not None
    assert [artist.name for artist in duet.artists] == ["Queen & David Bowie"]


async def test_a_compilation_gets_various_artists(mass: MusicAssistant, library: Library) -> None:
    """An album of several artists with a track number each is a compilation."""
    for number, artist in ((1, "ABBA"), (2, "Queen"), (3, "Blondie")):
        library.add(f"Hits/{number}.mp3", artist=artist, album="Hits", track=str(number))
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Various Artists": ["1", "2", "3"]}


async def test_the_compilation_flag_gets_various_artists(
    mass: MusicAssistant, library: Library
) -> None:
    """An album whose tracks are flagged as a compilation gets Various Artists."""
    for number in (1, 2):
        library.add(f"Queen/Tribute/{number}.mp3", artist="Queen", album="Tribute", compilation="1")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Tribute / Various Artists": ["1", "2"]}


async def test_same_named_albums_of_two_artists_in_one_folder_stay_apart(
    mass: MusicAssistant, library: Library
) -> None:
    """Tracks with the same numbers in one folder are an album per artist, not a compilation."""
    for number in (1, 2):
        library.add(f"Downloads/queen{number}.mp3", artist="Queen", album="Hits", track=str(number))
        library.add(f"Downloads/abba{number}.mp3", artist="ABBA", album="Hits", track=str(number))
    library.add("Downloads/queen3.mp3", artist="Queen feat. Someone", album="Hits", track="3")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {
        "Hits / ABBA": ["abba1", "abba2"],
        "Hits / Queen": ["queen1", "queen2", "queen3"],
    }


async def test_the_album_artist_tag_always_wins(mass: MusicAssistant, library: Library) -> None:
    """A track with an album artist tag keeps it, whatever the other tracks say."""
    library.add("Hits/1.mp3", artist="ABBA", album="Hits", albumartist="DJ Mix", track="1")
    library.add("Hits/2.mp3", artist="Queen", album="Hits", albumartist="DJ Mix", track="2")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / DJ Mix": ["1", "2"]}


async def test_disc_folders_count_as_one_album(mass: MusicAssistant, library: Library) -> None:
    """The tracks in the disc folders of an album are counted together."""
    for disc, artist in ((1, "ABBA"), (2, "Queen")):
        for number in (1, 2):
            library.add(
                f"Hits/CD{disc}/{disc}-{number}.mp3",
                artist=artist,
                album="Hits",
                disc=str(disc),
                track=str(number),
            )
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Various Artists": ["1-1", "1-2", "2-1", "2-2"]}


async def test_disc_folders_without_disc_tags_count_as_one_album(
    mass: MusicAssistant, library: Library
) -> None:
    """Without disc tags, the disc folders of a compilation still make one album."""
    for disc, artist in ((1, "ABBA"), (2, "Queen")):
        for number in (1, 2):
            library.add(
                f"Hits/CD{disc}/{disc}-{number}.mp3", artist=artist, album="Hits", track=str(number)
            )
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Various Artists": ["1-1", "1-2", "2-1", "2-2"]}


async def test_files_in_the_root_folder_get_their_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """Files directly in the folder of the source are an album like any other."""
    for number in (1, 2):
        library.add(f"{number}.mp3", artist="Queen", album="Hits", track=str(number))
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Queen": ["1", "2"]}


async def test_each_file_is_read_once(mass: MusicAssistant, library: Library) -> None:
    """A sync reads the tags of every file once, also when they decide another file's album."""
    for number in range(1, 41):
        library.add(f"Downloads/{number:02}.mp3", artist=f"Artist {number % 3}", album="Mix")
    provider = await _load_provider(mass, library)

    read = await _sync(provider, library)
    assert read == sorted(f"{number:02}.mp3" for number in range(1, 41))

    # the added file and the files of its album, each once
    library.add("Downloads/41.mp3", artist="Artist 1", album="Mix")
    assert await _sync(provider, library) == sorted(f"{number:02}.mp3" for number in range(1, 42))
    assert list(await _albums(mass)) == ["Mix / Various Artists"]


@pytest.mark.parametrize("folder", ["Queen/Greatest Hits", "Downloads"])
async def test_various_artists_albums_are_read_again_once(
    mass: MusicAssistant, library: Library, folder: str
) -> None:
    """
    The first sync after the update reads the files of the Various Artists albums again.

    The library holds what an earlier version made of an album without album artist tags: an
    album of Various Artists. The rule now gives it its artist, and leaves no album behind.
    """
    for number in (1, 2):
        library.add(
            f"{folder}/{number}.mp3",
            artist="Queen",
            album="Greatest Hits",
            albumartist="Various Artists",
        )
    library.add("ABBA/Gold/1.mp3", artist="ABBA", album="Gold", albumartist="ABBA")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert set(await _albums(mass)) == {"Gold / ABBA", "Greatest Hits / Various Artists"}
    # the files as they are, without the album artist tag the earlier version did not need
    for number in (1, 2):
        del library.tags[str(library.root / folder / f"{number}.mp3")]["albumartist"]
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_VARIOUS_ARTISTS_REREAD_DUE, True)

    assert await _sync(provider, library) == ["1.mp3", "2.mp3"]
    assert await _albums(mass) == {
        "Gold / ABBA": ["1"],
        "Greatest Hits / Queen": ["1", "2"],
    }
    assert not [
        artist
        for artist in await mass.music.artists.library_items()
        if artist.name == "Various Artists"
    ]
    assert not mass.config.get_raw_provider_config_value(
        INSTANCE_ID, CONF_VARIOUS_ARTISTS_REREAD_DUE, False
    )
    assert await _sync(provider, library) == []


async def test_a_source_that_built_albums_another_way_reads_all_files_again(
    mass: MusicAssistant, library: Library
) -> None:
    """A source that is due to read all files reads them all, not only those of Various Artists."""
    library.add("Queen/Greatest Hits/1.mp3", artist="Queen", album="Greatest Hits")
    library.add("ABBA/Gold/1.mp3", artist="ABBA", album="Gold", albumartist="ABBA")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_VARIOUS_ARTISTS_REREAD_DUE, True)

    assert await _sync(provider, library) == ["1.mp3", "1.mp3"]

    assert await _sync(provider, library) == []


async def _flat_album(mass: MusicAssistant, library: Library) -> LocalFileSystemProvider:
    """
    Sync a flat folder with an album of Queen and a stray track of ABBA in it.

    :param mass: The server to load the source on.
    :param library: The folder of the source.
    """
    for number in (1, 2, 3):
        library.add(f"Downloads/{number}.mp3", artist="Queen", album="Hits", track=str(number))
    library.add("Downloads/stray.mp3", artist="ABBA", album="Hits", track="4")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {"Hits / Various Artists": ["1", "2", "3", "stray"]}
    return provider


async def test_an_added_track_of_another_artist_takes_the_album_along(
    mass: MusicAssistant, library: Library
) -> None:
    """A track of another artist added to an album makes the whole album a compilation."""
    for number in (1, 2, 3):
        library.add(f"Downloads/{number}.mp3", artist="Queen", album="Hits", track=str(number))
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {"Hits / Queen": ["1", "2", "3"]}

    library.add("Downloads/4.mp3", artist="ABBA", album="Hits", track="4")
    assert await _sync(provider, library) == ["1.mp3", "2.mp3", "3.mp3", "4.mp3"]

    assert await _albums(mass) == {"Hits / Various Artists": ["1", "2", "3", "4"]}


async def test_a_compilation_that_arrives_file_by_file_ends_up_whole(
    mass: MusicAssistant, library: Library
) -> None:
    """The first file of a compilation does not keep the album under its own artist."""
    library.add("Downloads/1.mp3", artist="ABBA", album="Hits", track="1")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {"Hits / ABBA": ["1"]}

    library.add("Downloads/2.mp3", artist="Queen", album="Hits", track="2")
    library.add("Downloads/3.mp3", artist="Slade", album="Hits", track="3")
    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Various Artists": ["1", "2", "3"]}


async def test_removing_a_stray_track_gives_the_album_its_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """Without the one track of another artist, the album goes to its own artist."""
    provider = await _flat_album(mass, library)

    library.remove("Downloads/stray.mp3")
    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Queen": ["1", "2", "3"]}
    assert not await mass.music.artists.library_items(search="Various Artists")


async def test_correcting_a_stray_track_gives_the_album_its_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """A track whose artist is corrected to that of the album gives the album its artist."""
    provider = await _flat_album(mass, library)

    library.change("Downloads/stray.mp3", artist="Queen", album="Hits", track="4")
    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Queen": ["1", "2", "3", "stray"]}
    assert not await mass.music.artists.library_items(search="Various Artists")


async def test_an_album_folder_becomes_a_compilation_with_a_track_of_another_artist(
    mass: MusicAssistant, library: Library
) -> None:
    """The one album of an album folder gets Various Artists when a track of another is added."""
    for number in (1, 2):
        library.add(f"Hits/{number}.mp3", artist="Queen", album="Hits", track=str(number))
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {"Hits / Queen": ["1", "2"]}

    library.add("Hits/3.mp3", artist="ABBA", album="Hits", track="3")
    await _sync(provider, library)

    assert await _albums(mass) == {"Hits / Various Artists": ["1", "2", "3"]}


async def test_an_album_follows_a_disc_folder_that_is_added_or_removed(
    mass: MusicAssistant, library: Library
) -> None:
    """The album of an album folder follows a whole disc folder that is added or removed."""
    for number in (1, 2):
        library.add(f"Hits/CD1/1-{number}.mp3", artist="Queen", album="Hits", track=str(number))
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {"Hits / Queen": ["1-1", "1-2"]}

    for number in (1, 2):
        library.add(f"Hits/CD2/2-{number}.mp3", artist="ABBA", album="Hits", track=str(number))
    await _sync(provider, library)
    assert await _albums(mass) == {"Hits / Various Artists": ["1-1", "1-2", "2-1", "2-2"]}

    for number in (1, 2):
        library.remove(f"Hits/CD2/2-{number}.mp3")
    (library.root / "Hits/CD2").rmdir()
    await _sync(provider, library)
    assert await _albums(mass) == {"Hits / Queen": ["1-1", "1-2"]}


async def test_an_added_file_of_a_tagged_folder_is_read_alone(
    mass: MusicAssistant, library: Library
) -> None:
    """A folder whose files all have an album artist tag reads only the added file."""
    for number in (1, 2):
        library.add(f"Hits/{number}.mp3", artist="Queen", album="Hits", albumartist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    library.add("Hits/3.mp3", artist="ABBA", album="Hits", albumartist="Queen")

    assert await _sync(provider, library) == ["3.mp3"]


async def test_an_added_file_reads_only_the_files_of_its_own_album_again(
    mass: MusicAssistant, library: Library
) -> None:
    """In a folder of several albums, only the untagged files of the changed album are read."""
    for album in range(1, 6):
        for number in (1, 2, 3):
            library.add(
                f"Downloads/{album}-{number}.mp3",
                artist=f"Artist {album}",
                album=f"Album {album}",
                track=str(number),
            )
    library.add(
        "Downloads/2-tagged.mp3", artist="Artist 2", album="Album 2", albumartist="Artist 2"
    )
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    library.add("Downloads/2-4.mp3", artist="Stray", album="Album 2", track="4")

    assert await _sync(provider, library) == ["2-1.mp3", "2-2.mp3", "2-3.mp3", "2-4.mp3"]
    assert "Album 2 / Various Artists" in await _albums(mass)


async def _files_without_track(mass: MusicAssistant, library: Library) -> list[str]:
    """
    Return the files of the library that no library track maps to.

    :param mass: The server that holds the library.
    :param library: The folder of the source.
    """
    paths = sorted(Path(path).relative_to(library.root).as_posix() for path in library.tags)
    return [
        path
        for path in paths
        if await mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID) is None
    ]


async def test_an_album_kept_in_two_folders_settles_after_a_change(
    mass: MusicAssistant, library: Library
) -> None:
    """Two copies of an album without album artist tags are not read again sync after sync."""
    for folder in ("Backup", "Music"):
        for number in (1, 2, 3):
            library.add(
                f"{folder}/Hits/{number}.mp3", artist="Queen", album="Hits", track=str(number)
            )
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _files_without_track(mass, library) == []

    # a change in each copy, so both folders read their other files again in one sync
    library.change("Music/Hits/1.mp3", artist="Queen", album="Hits", track="1", genre="Rock")
    library.change("Backup/Hits/2.mp3", artist="Queen", album="Hits", track="2", genre="Rock")
    await _sync(provider, library)
    # one more sync, for a file the change left without a track to be added again
    await _sync(provider, library)

    assert await _sync(provider, library) == []
    assert await _files_without_track(mass, library) == []


async def test_a_copy_that_becomes_another_track_leaves_its_other_copy(
    mass: MusicAssistant, library: Library
) -> None:
    """A copy of a file that is given another title no longer shares a track with the other copy."""
    for folder in ("Backup", "Music"):
        for number in (1, 2):
            library.add(
                f"{folder}/Hits/{number}.mp3", artist="Queen", album="Hits", track=str(number)
            )
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    library.change("Music/Hits/1.mp3", artist="Queen", album="Hits", track="1", title="Remix")
    await _sync(provider, library)
    await _sync(provider, library)

    names = {}
    for path in ("Backup/Hits/1.mp3", "Music/Hits/1.mp3"):
        track = await mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID)
        assert track is not None
        names[path] = track.name
    assert names == {"Backup/Hits/1.mp3": "1", "Music/Hits/1.mp3": "Remix"}
    assert await _sync(provider, library) == []
