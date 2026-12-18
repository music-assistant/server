"""Tests for syncing the library of a real MPD into Music Assistant."""

from __future__ import annotations

import asyncio
import shutil
from typing import TYPE_CHECKING
from unittest.mock import patch

from tests.common import wait_for_sync_completion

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
