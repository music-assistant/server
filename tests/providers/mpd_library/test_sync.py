"""Tests for syncing the library of a real MPD into Music Assistant."""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import TYPE_CHECKING
from unittest.mock import patch

from tests.common import wait_for_sync_completion

from .conftest import _ffmpeg

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.mpd_library.provider import MPDLibraryProvider

    from .conftest import MPDServer


async def _sync(mass: MusicAssistant, provider: MPDLibraryProvider) -> None:
    """
    Run a full library sync of the provider and wait for it.

    :param mass: The Music Assistant the provider runs in.
    :param provider: The provider.
    """
    async with wait_for_sync_completion(mass):
        await mass.music.start_sync(providers=[provider.instance_id])


async def _library(mass: MusicAssistant, provider: MPDLibraryProvider) -> dict[str, set[str]]:
    """
    Return the names of the library items of each media type that the provider maps.

    :param mass: The Music Assistant the provider runs in.
    :param provider: The provider.
    """
    result: dict[str, set[str]] = {}
    for controller in (mass.music.artists, mass.music.albums, mass.music.tracks):
        items = await controller.library_items(provider=provider.instance_id)
        result[controller.media_type.value] = {item.name for item in items}
    return result


async def test_the_library_is_synced_and_kept_up_to_date(
    e2e_mass: MusicAssistant, provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """A sync adds the songs of MPD; a song removed from MPD leaves the library on the next."""
    await _sync(e2e_mass, provider)
    library = await _library(e2e_mass, provider)

    assert library["track"] == {"Song #1", "Second", "Wéird", "Embedded", "untagged"}
    assert library["album"] == {"Al bum", 'Odd "Album"'}
    assert {"Art'ist", "Guest", 'Back\\slash "Quote"', "Painter"} <= library["artist"]

    (mpd_server.music_directory / "Pictures/embedded.mp3").unlink()
    await mpd_server.update()
    await _sync(e2e_mass, provider)

    assert "Embedded" not in (await _library(e2e_mass, provider))["track"]


async def test_an_unchanged_library_is_not_written_again(
    e2e_mass: MusicAssistant, provider: MPDLibraryProvider
) -> None:
    """A sync of an unchanged MPD database changes no track of the library."""
    await _sync(e2e_mass, provider)
    tracks = e2e_mass.music.tracks

    with (
        patch.object(tracks, "update_item_in_library", wraps=tracks.update_item_in_library) as spy,
        patch.object(tracks, "add_item_to_library", wraps=tracks.add_item_to_library) as add,
    ):
        await _sync(e2e_mass, provider)

    assert not spy.called
    assert not add.called


async def test_new_tags_of_a_song_reach_the_library(
    e2e_mass: MusicAssistant, provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """A song whose tags changed in MPD shows its new title and artists after the next sync."""
    await _sync(e2e_mass, provider)
    _retag(mpd_server, "Pictures/embedded.mp3", title="Retitled")
    # both artists stay in the library (Art'ist as the album artist): only the track changes
    _retag(mpd_server, "Art'ist/Al bum/02.flac", artist="Guest")
    await mpd_server.update()

    await _sync(e2e_mass, provider)

    library = await _library(e2e_mass, provider)
    assert "Retitled" in library["track"]
    assert "Embedded" not in library["track"]
    track = await e2e_mass.music.tracks.get_library_item_by_prov_id(
        "Art'ist/Al bum/02.flac", provider.instance_id
    )
    assert track is not None
    assert [artist.name for artist in track.artists] == ["Guest"]


async def test_a_database_update_of_mpd_starts_a_sync(
    e2e_mass: MusicAssistant, provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """When MPD reports a changed database, the provider syncs it on its own."""
    new_song = mpd_server.music_directory / "Other/new song.mp3"
    shutil.copy(mpd_server.music_directory / "Other/untagged.mp3", new_song)

    with patch("music_assistant.providers.mpd_library.provider.SYNC_DEBOUNCE", 0.1):
        await mpd_server.update()
        for _ in range(200):
            if "new song" in (await _library(e2e_mass, provider))["track"]:
                break
            await asyncio.sleep(0.1)

    assert "new song" in (await _library(e2e_mass, provider))["track"]


def _retag(mpd_server: MPDServer, uri: str, **tags: str) -> None:
    """
    Change tags of a song of the music directory, and its modification time with them.

    :param mpd_server: The MPD whose music directory holds the song.
    :param uri: The song's uri.
    :param tags: The tags to set, by their ffmpeg names.
    """
    song = mpd_server.music_directory / uri
    retagged = song.with_name(f"retagged{song.suffix}")
    metadata = [arg for key, value in tags.items() for arg in ("-metadata", f"{key}={value}")]
    _ffmpeg("-i", str(song), "-map", "0", "-c", "copy", *metadata, str(retagged))
    retagged.replace(song)
    # MPD tells changes by the modification time, which counts whole seconds
    modified = song.stat().st_mtime + 10
    os.utime(song, (modified, modified))
