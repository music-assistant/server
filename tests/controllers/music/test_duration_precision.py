"""Tests that the library keeps the duration of a track and an audiobook as it was given."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import DB_TABLE_AUDIOBOOKS, DB_TABLE_TRACKS
from music_assistant.mass import MusicAssistant

INSTANCE_ID = "test_instance"
# a duration as it is given, and how the INTEGER column of the library holds it
_DURATIONS = [(275.243, "real"), (275, "integer"), (275.0, "integer")]


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance: these tests only touch the library."""
    return music_mass


def _mapping(item_id: str) -> set[ProviderMapping]:
    """Return the provider mapping of an item that is in the library of its provider."""
    return {
        ProviderMapping(
            item_id=item_id,
            provider_domain="test",
            provider_instance=INSTANCE_ID,
            in_library=True,
        )
    }


def _track(duration: float) -> Track:
    """Return a track as a provider reports it."""
    return Track(
        item_id="track_1",
        provider=INSTANCE_ID,
        name="Test Track",
        duration=duration,
        provider_mappings=_mapping("track_1"),
        artists=UniqueList(
            [
                Artist(
                    item_id="artist_1",
                    provider=INSTANCE_ID,
                    name="Test Artist",
                    provider_mappings=_mapping("artist_1"),
                )
            ]
        ),
    )


def _audiobook(duration: float) -> Audiobook:
    """Return an audiobook as a provider reports it."""
    return Audiobook(
        item_id="book_1",
        provider=INSTANCE_ID,
        name="Test Audiobook",
        duration=duration,
        provider_mappings=_mapping("book_1"),
    )


async def _stored(mass: MusicAssistant, table: str, item_id: str) -> tuple[float, str]:
    """Return the duration a library table holds for an item, and its storage class."""
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT duration, typeof(duration) AS storage FROM {table} WHERE item_id = :item_id",
        {"item_id": int(item_id)},
    )
    return rows[0]["duration"], rows[0]["storage"]


@pytest.mark.parametrize(("duration", "storage"), _DURATIONS)
async def test_track_duration_comes_back_from_the_library(
    mass: MusicAssistant, duration: float, storage: str
) -> None:
    """A fraction of a second survives the library, a whole number stays an integer in it."""
    added = await mass.music.tracks.add_item_to_library(_track(duration))

    assert added.duration == duration
    assert (await mass.music.tracks.get_library_item(added.item_id)).duration == duration
    assert [x.duration for x in await mass.music.tracks.library_items()] == [duration]
    assert await _stored(mass, DB_TABLE_TRACKS, added.item_id) == (duration, storage)


@pytest.mark.parametrize(("duration", "storage"), _DURATIONS)
async def test_audiobook_duration_comes_back_from_the_library(
    mass: MusicAssistant, duration: float, storage: str
) -> None:
    """A fraction of a second survives the library, a whole number stays an integer in it."""
    added = await mass.music.audiobooks.add_item_to_library(_audiobook(duration))

    assert added.duration == duration
    assert (await mass.music.audiobooks.get_library_item(added.item_id)).duration == duration
    assert [x.duration for x in await mass.music.audiobooks.library_items()] == [duration]
    assert await _stored(mass, DB_TABLE_AUDIOBOOKS, added.item_id) == (duration, storage)


async def test_track_duration_update_keeps_the_fraction(mass: MusicAssistant) -> None:
    """An update of a library track writes the fraction of its new duration."""
    added = await mass.music.tracks.add_item_to_library(_track(275))

    updated = await mass.music.tracks.update_item_in_library(
        added.item_id, _track(275.243), overwrite=True
    )

    assert updated.duration == 275.243
    assert await _stored(mass, DB_TABLE_TRACKS, added.item_id) == (275.243, "real")


@pytest.mark.parametrize(("duration", "position"), [(275, 275), (275.243, 275)])
async def test_played_item_is_reported_at_its_last_whole_second(
    mass: MusicAssistant, duration: float, position: int
) -> None:
    """An item marked as played is reported to its provider at its end, in whole seconds."""
    library_track = await mass.music.tracks.add_item_to_library(_track(duration))

    with patch.object(mass.music, "_forward_play_report", AsyncMock()) as forward_play_report:
        await mass.music.mark_item_played(library_track, fully_played=True)

    assert forward_play_report.await_args is not None
    reported = forward_play_report.await_args.kwargs["position"]
    assert reported == position
    assert type(reported) is int
