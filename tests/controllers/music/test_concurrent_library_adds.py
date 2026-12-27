"""Tests for tracks added to the library by several tasks at once."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal

import pytest
from music_assistant_models.enums import ExternalID

from music_assistant.constants import DB_TABLE_ALBUM_TRACKS

from .helpers import create_album, create_track

if TYPE_CHECKING:
    from music_assistant_models.media_items import Track

    from music_assistant.mass import MusicAssistant

RECORDING_ID = "4b2d0c4e-9f6a-4f53-8c1e-2a7b9d3e5f01"


class _WatchedLock(asyncio.Lock):
    """An asyncio lock that tells when a task has to wait for it."""

    def __init__(self) -> None:
        """Initialize an unlocked lock."""
        super().__init__()
        self.waited_for = asyncio.Event()

    async def acquire(self) -> Literal[True]:
        """Acquire the lock, telling first when another task holds it."""
        if self.locked():
            self.waited_for.set()
        return await super().acquire()


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance: these tests only touch the library."""
    return music_mass


def _intro(disc: int) -> Track:
    """
    Return the "Intro" on a disc of an album that has the same recording on both discs.

    :param disc: The disc number of the track.
    """
    track = create_track("spotify_1", f"intro-{disc}", name="Intro")
    track.album = create_album("spotify_1", "album1")
    track.disc_number = disc
    track.track_number = 1
    track.external_ids.add((ExternalID.MB_RECORDING, RECORDING_ID))
    return track


async def test_one_recording_on_two_discs_added_at_once_stays_two_tracks(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A track added while the same recording on the other disc is half stored gets its own row."""
    tracks = mass.music.tracks
    lock = _WatchedLock()
    monkeypatch.setattr(tracks, "_db_add_lock", lock)
    set_track_album = tracks._set_track_album
    first_stored = asyncio.Event()
    finish_first = asyncio.Event()

    async def _set_track_album_held(*args: Any, **kwargs: Any) -> None:
        # the first track is in the library before it is on its album
        if not first_stored.is_set():
            first_stored.set()
            await finish_first.wait()
        await set_track_album(*args, **kwargs)

    monkeypatch.setattr(tracks, "_set_track_album", _set_track_album_held)

    first = asyncio.create_task(tracks.add_item_to_library(_intro(1)))
    await first_stored.wait()
    second = asyncio.create_task(tracks.add_item_to_library(_intro(2)))
    waited_for = asyncio.create_task(lock.waited_for.wait())
    # the second add runs until it waits for the first one, or is done
    await asyncio.wait({second, waited_for}, return_when=asyncio.FIRST_COMPLETED)
    waited_for.cancel()
    finish_first.set()
    await asyncio.gather(first, second)

    album = await mass.music.albums.get_library_item_by_prov_id("album1", "spotify_1")
    assert album is not None
    rows = await mass.music.database.get_rows(
        DB_TABLE_ALBUM_TRACKS, {"album_id": int(album.item_id)}
    )
    assert sorted(row["disc_number"] for row in rows) == [1, 2]
