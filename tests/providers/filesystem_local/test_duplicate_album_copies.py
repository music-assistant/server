"""Tests for a track that has several files on one Local files source."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    INSTANCE_ID,
    Library,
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


async def test_a_changed_file_keeps_the_copy_in_another_folder(
    mass: MusicAssistant, library: Library
) -> None:
    """Both copies of an album without album artist stay on their tracks when files change."""
    provider = await _two_copies(mass, library)

    library.change("A/Album/01.mp3", artist="Artist", album="Album", title="Song 1", track="1")
    library.change("B/Album/02.mp3", artist="Artist", album="Album", title="Song 2", track="2")
    await _sync(provider, library)

    assert await _files_per_track(mass) == {
        f"Song {number}": [f"A/Album/0{number}.mp3", f"B/Album/0{number}.mp3"]
        for number in (1, 2, 3)
    }
    assert await _sync(provider, library) == []


async def test_a_copy_retagged_as_another_song_leaves_the_other_copy(
    mass: MusicAssistant, library: Library
) -> None:
    """A copy that names another song now leaves the other copy on a track of its own."""
    provider = await _two_copies(mass, library)

    library.change("A/Album/01.mp3", artist="Artist", album="Album", title="Song X", track="1")
    await _sync(provider, library)
    await _sync(provider, library)

    files = await _files_per_track(mass)
    assert files["Song X"] == ["A/Album/01.mp3"]
    assert files["Song 1"] == ["B/Album/01.mp3"]
    assert await _sync(provider, library) == []


async def _two_copies(mass: MusicAssistant, library: Library) -> LocalFileSystemProvider:
    """Add an album without album artist in two folders and return the synced source."""
    for folder in ("A", "B"):
        for number in (1, 2, 3):
            library.add(
                f"{folder}/Album/0{number}.mp3",
                artist="Artist",
                album="Album",
                title=f"Song {number}",
                track=str(number),
            )
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    return provider


async def _files_per_track(mass: MusicAssistant) -> dict[str, list[str]]:
    """Return the files of the source per library track name."""
    return {
        track.name: sorted(
            x.item_id for x in track.provider_mappings if x.provider_instance == INSTANCE_ID
        )
        for track in await mass.music.tracks.library_items()
    }
