"""Tests for library tracks of a Local files source that are marked unavailable."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    Library,
    _load_provider,
    _sync,
)

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant

CUE_SHEET = """\
PERFORMER "Artist"
TITLE "Album"
FILE "album.flac" WAVE
  TRACK 01 AUDIO
    TITLE "Song 1"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Song 2"
    INDEX 01 01:00:00
"""


@pytest.fixture(name="library")
def library_fixture(tmp_path: Path) -> Library:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return Library(tmp_path)


@pytest.mark.parametrize("cue_sheet", [False, True], ids=["audio_files", "cue_sheet"])
async def test_a_sync_brings_back_tracks_whose_file_is_found(
    mass: MusicAssistant, library: Library, cue_sheet: bool
) -> None:
    """Unavailable tracks are available after a sync that finds their unchanged file."""
    if cue_sheet:
        library.add("Artist/Album/album.flac", artist="Artist", album="Album")
        (library.root / "Artist/Album/album.cue").write_text(CUE_SHEET, encoding="utf-8")
    else:
        for number in ("1", "2"):
            library.add(
                f"Artist/Album/{number}.mp3", artist="Artist", album="Album", title=f"Song {number}"
            )
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    await _mark_all_unavailable(mass)
    assert await _availability(mass) == {"Song 1": False, "Song 2": False}

    assert await _sync(provider, library) == []

    assert await _availability(mass) == {"Song 1": True, "Song 2": True}


async def test_tracks_of_a_cue_sheet_without_its_audio_file_stay_unavailable(
    mass: MusicAssistant, library: Library
) -> None:
    """Tracks of a CUE sheet are only available again once its audio file is back."""
    library.add("Artist/Album/album.flac", artist="Artist", album="Album")
    (library.root / "Artist/Album/album.cue").write_text(CUE_SHEET, encoding="utf-8")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    await _mark_all_unavailable(mass)

    library.remove("Artist/Album/album.flac")
    await _sync(provider, library)
    assert await _availability(mass) == {"Song 1": False, "Song 2": False}

    library.add("Artist/Album/album.flac", artist="Artist", album="Album")
    await _sync(provider, library)
    assert await _availability(mass) == {"Song 1": True, "Song 2": True}


async def test_a_track_on_a_share_that_is_down_stays_unavailable(
    mass: MusicAssistant, library: Library
) -> None:
    """A sync leaves a track unavailable while the share that holds its file is down."""
    library.add("Local/1.mp3", artist="Artist", album="Album", title="Song 1")
    library.add("Share/2.mp3", artist="Artist", album="Album", title="Song 2")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    await _mark_all_unavailable(mass)

    library.remove("Share/2.mp3")
    with patch.object(
        mass.storage,
        "get_unavailable_locations",
        AsyncMock(return_value=[str(library.root / "Share")]),
    ):
        await _sync(provider, library)

    assert await _availability(mass) == {"Song 1": True, "Song 2": False}


async def _mark_all_unavailable(mass: MusicAssistant) -> None:
    """Mark every library track unavailable, as playing it does when its file is not found."""
    for track in await mass.music.tracks.library_items():
        for mapping in track.provider_mappings:
            await mass.music.mark_provider_mapping_unavailable(track, mapping)


async def _availability(mass: MusicAssistant) -> dict[str, bool]:
    """Return whether each library track is available, by track name."""
    return {track.name: track.available for track in await mass.music.tracks.library_items()}
