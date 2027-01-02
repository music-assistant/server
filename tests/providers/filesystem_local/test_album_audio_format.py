"""Tests for the audio format of an album on a Local files source."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.providers.filesystem_local.constants import CONF_REREAD_ALL_FILES_DUE
from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    INSTANCE_ID,
    Library,
    _load_provider,
    _sync,
)

if TYPE_CHECKING:
    from music_assistant.helpers.tags import AudioTags
    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.filesystem_local import LocalFileSystemProvider

# content type, channels, bit depth and sample rate
type Format = tuple[ContentType, int, int, int]

STEREO: Format = (ContentType.FLAC, 2, 16, 44100)
SURROUND: Format = (ContentType.FLAC, 6, 24, 48000)
NO_FORMAT: Format = (ContentType.UNKNOWN, 2, 16, 44100)


class TwoFormatLibrary(Library):
    """A folder of dummy audio files, where those in the folder Surround are 5.1 files."""

    async def parse(self, path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
        """
        Return the tags of a file, as the tag reader does.

        :param path: The absolute path of the file.
        """
        tags = await super().parse(path)
        folder = Path(path).relative_to(self.root).parts[0]
        _, channels, bit_depth, sample_rate = SURROUND if folder == "Surround" else STEREO
        return replace(
            tags,
            format="flac",
            channels=channels,
            bits_per_sample=bit_depth,
            sample_rate=sample_rate,
        )


@pytest.fixture(name="library")
def library_fixture(tmp_path: Path) -> TwoFormatLibrary:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return TwoFormatLibrary(tmp_path)


async def test_each_folder_of_an_album_has_the_format_of_its_files(
    mass: MusicAssistant, library: TwoFormatLibrary
) -> None:
    """A stereo and a 5.1 folder of one album are told apart by their audio format."""
    await _stereo_and_surround(mass, library)

    assert await _album_formats(mass) == {"Stereo/Album": STEREO, "Surround/Album": SURROUND}


async def test_a_changed_file_gives_its_folder_the_format(
    mass: MusicAssistant, library: TwoFormatLibrary
) -> None:
    """A changed file fills in the format of its own folder only."""
    provider = await _stereo_and_surround(mass, library)
    await _clear_album_formats(mass)

    library.change("Surround/Album/01.flac", **_tags(1))
    await _sync(provider, library)

    assert await _album_formats(mass) == {"Stereo/Album": NO_FORMAT, "Surround/Album": SURROUND}


async def test_reading_all_files_again_gives_every_folder_its_format(
    mass: MusicAssistant, library: TwoFormatLibrary
) -> None:
    """A sync that reads all files again fills in the format of albums stored without one."""
    provider = await _stereo_and_surround(mass, library)
    await _clear_album_formats(mass)

    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)
    await _sync(provider, library)

    assert await _album_formats(mass) == {"Stereo/Album": STEREO, "Surround/Album": SURROUND}


def _tags(number: int) -> dict[str, str]:
    """Return the tags of a track of the album."""
    return {
        "artist": "Artist",
        "albumartist": "Artist",
        "album": "Album",
        "title": f"Song {number}",
        "track": str(number),
    }


async def _stereo_and_surround(
    mass: MusicAssistant, library: TwoFormatLibrary
) -> LocalFileSystemProvider:
    """Add an album as a stereo and as a 5.1 folder and return the synced source."""
    for folder in ("Stereo", "Surround"):
        for number in (1, 2):
            library.add(f"{folder}/Album/0{number}.flac", **_tags(number))
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    return provider


async def _clear_album_formats(mass: MusicAssistant) -> None:
    """Store the album without the audio format of its folders."""
    (album,) = await mass.music.albums.library_items()
    for folder in ("Stereo/Album", "Surround/Album"):
        await mass.music.update_provider_mapping(
            MediaType.ALBUM, album.item_id, INSTANCE_ID, folder, audio_format=AudioFormat()
        )
    assert set((await _album_formats(mass)).values()) == {NO_FORMAT}


async def _album_formats(mass: MusicAssistant) -> dict[str, Format]:
    """Return the stored audio format per folder of the only album in the library."""
    (album,) = await mass.music.albums.library_items()
    return {
        mapping.item_id: (
            mapping.audio_format.content_type,
            mapping.audio_format.channels,
            mapping.audio_format.bit_depth,
            mapping.audio_format.sample_rate,
        )
        for mapping in album.provider_mappings
        if mapping.provider_instance == INSTANCE_ID
    }
