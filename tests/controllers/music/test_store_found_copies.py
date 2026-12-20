"""Tests for storing the copies of an item found on other music sources."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import Mock

from music_assistant_models.enums import EventType
from music_assistant_models.media_items import Artist, ProviderMapping, Track, UniqueList

if TYPE_CHECKING:
    import pytest

    from music_assistant.mass import MusicAssistant

IHEART = "iheartradio--free"
SPOTIFY = "spotify--ogg"
IHEART_ID = "catalog-1"
SPOTIFY_ID = "spotify-1"


def _mapping(instance_id: str, item_id: str, available: bool = True) -> ProviderMapping:
    """Return a mapping of an item on the given provider instance."""
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        available=available,
    )


async def test_the_row_of_a_found_track_stays_out_of_the_library(
    music_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row holds both copies, is found by the provider track and is not in the library."""
    signal_event = Mock()
    monkeypatch.setattr(music_mass, "signal_event", signal_event)
    track = Track(
        item_id=IHEART_ID,
        provider=IHEART,
        name="Song",
        duration=200,
        provider_mappings={_mapping(IHEART, IHEART_ID, available=False)},
        artists=UniqueList(
            [
                Artist(
                    item_id="artist-1",
                    provider=IHEART,
                    name="Artist",
                    provider_mappings={_mapping(IHEART, "artist-1")},
                )
            ]
        ),
    )
    found = _mapping(SPOTIFY, SPOTIFY_ID)

    stored = await music_mass.music.tracks.store_found_copies(track, [found])

    assert stored == [found]
    row = await music_mass.music.tracks.get_library_item_by_prov_id(IHEART_ID, IHEART)
    assert row is not None
    assert {(m.provider_instance, m.item_id) for m in row.provider_mappings} == {
        (IHEART, IHEART_ID),
        (SPOTIFY, SPOTIFY_ID),
    }
    assert await music_mass.music.tracks.library_items() == []
    assert not [
        call for call in signal_event.call_args_list if call.args[0] == EventType.MEDIA_ITEM_ADDED
    ]
