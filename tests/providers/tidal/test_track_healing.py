"""Tests that healing a replaced Tidal track keeps its place in the user's library."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, patch

import pytest
from music_assistant_models.enums import ExternalID, MediaType, ProviderType
from music_assistant_models.media_items import Artist, ProviderMapping, Track
from music_assistant_models.unique_list import UniqueList

from music_assistant.providers.tidal.provider import TidalProvider
from tests.common import wait_for_cache_writes

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from music_assistant.mass import MusicAssistant

    Heal = Callable[[TidalProvider], Awaitable[None]]

INSTANCE_ID = "tidal_test"
STALE_ID = "111"
LIVE_ID = "222"
ISRC = "USABC2600001"
# an in-library Tidal mapping next to the stale one: another id, or the same id on another account
OTHER_IN_LIBRARY = [
    pytest.param(None, id="no-other-mapping"),
    pytest.param(
        ProviderMapping(
            item_id="333", provider_domain="tidal", provider_instance=INSTANCE_ID, in_library=True
        ),
        id="other-id",
    ),
    pytest.param(
        ProviderMapping(
            item_id=STALE_ID, provider_domain="tidal", provider_instance="tidal--2", in_library=True
        ),
        id="other-account",
    ),
]


@pytest.fixture
async def provider(music_mass: MusicAssistant) -> TidalProvider:
    """Return a Tidal provider on a real library database and cache."""
    await music_mass.cache._setup_database()
    # removing the stale mapping drops its audio analysis
    music_mass.streams = Mock(audio_analysis=Mock(delete_audio_analysis=AsyncMock()))
    manifest = Mock(domain="tidal", type=ProviderType.MUSIC)
    config = Mock(instance_id=INSTANCE_ID, enabled=True)
    config.name = "Tidal"
    config.get_value.side_effect = lambda key, default=None: {"log_level": "GLOBAL"}.get(
        key, default
    )
    with patch.object(type(music_mass), "http_session", AsyncMock()):
        return TidalProvider(music_mass, manifest, config)


def _track(item_id: str, in_library: bool | None = None) -> Track:
    """Return the test track as Tidal lists it under the given id."""
    return Track(
        item_id=item_id,
        provider=INSTANCE_ID,
        name="Song",
        duration=200,
        artists=UniqueList(
            [
                Artist(
                    item_id="9",
                    provider=INSTANCE_ID,
                    name="Artist",
                    provider_mappings={
                        ProviderMapping(
                            item_id="9", provider_domain="tidal", provider_instance=INSTANCE_ID
                        )
                    },
                )
            ]
        ),
        external_ids={(ExternalID.ISRC, ISRC)},
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain="tidal",
                provider_instance=INSTANCE_ID,
                in_library=in_library,
            )
        },
    )


async def _heal_on_playback(provider: TidalProvider) -> None:
    """Resolve the stale id on playback and wait for the heal it schedules."""
    with (
        patch.object(provider.media, "get_track_id_by_isrc", AsyncMock(return_value=LIVE_ID)),
        patch.object(provider, "get_track", AsyncMock(return_value=_track(LIVE_ID))),
    ):
        assert await provider.resolve_live_track_id(STALE_ID) == LIVE_ID
        await wait_for_cache_writes(provider.mass)


async def _heal_on_replacement(provider: TidalProvider) -> None:
    """Note the replacement Tidal reports on a collection read and wait for the heal."""
    item = {
        "id": LIVE_ID,
        "type": "tracks",
        "meta": {"replacement": {"status": "REPLACED", "original": {"id": STALE_ID}}},
    }
    with patch.object(provider, "get_track", AsyncMock(return_value=_track(LIVE_ID))):
        provider.note_replaced_track(item)
        await wait_for_cache_writes(provider.mass)


async def _tidal_mappings(provider: TidalProvider, db_id: str | int) -> dict[str, bool | None]:
    """Return the in-library flag of each Tidal mapping of a library track."""
    item = await provider.mass.music.tracks.get_library_item(db_id)
    return {m.item_id: m.in_library for m in item.provider_mappings}


async def _library_ids(provider: TidalProvider) -> list[str]:
    """Return the ids of the tracks the library lists."""
    return [item.item_id for item in await provider.mass.music.tracks.library_items()]


async def _add_outside_library(
    provider: TidalProvider, other_mapping: ProviderMapping | None
) -> Track:
    """Store the test track under its stale id, which is not in the library."""
    track = _track(STALE_ID, in_library=False)
    if other_mapping:
        track.provider_mappings.add(other_mapping)
    return await provider.mass.music.tracks.add_item_to_library(track)


@pytest.mark.parametrize("heal", [_heal_on_playback, _heal_on_replacement])
async def test_healed_track_stays_in_library(provider: TidalProvider, heal: Heal) -> None:
    """A track in the library under a replaced id stays in the library under its live id."""
    tracks = provider.mass.music.tracks
    lib_track = await tracks.add_item_to_library(_track(STALE_ID, in_library=True))

    await heal(provider)

    assert await _tidal_mappings(provider, lib_track.item_id) == {LIVE_ID: True}
    assert await _library_ids(provider) == [lib_track.item_id]


async def test_heal_leaves_the_live_track_as_tidal_lists_it(provider: TidalProvider) -> None:
    """A heal does not mark the live track it reads, which the track cache stores, as in library."""
    tracks = provider.mass.music.tracks
    lib_track = await tracks.add_item_to_library(_track(STALE_ID, in_library=True))
    live_track = _track(LIVE_ID)

    with patch.object(provider, "get_track", AsyncMock(return_value=live_track)):
        await provider._heal_track_mapping(lib_track.item_id, STALE_ID, LIVE_ID)

    assert [m.in_library for m in live_track.provider_mappings] == [None]
    assert await _tidal_mappings(provider, lib_track.item_id) == {LIVE_ID: True}


@pytest.mark.parametrize("on_other_item", [False, True], ids=["same-item", "other-item"])
@pytest.mark.parametrize("heal", [_heal_on_playback, _heal_on_replacement])
async def test_healed_track_stays_in_library_with_known_live_id(
    provider: TidalProvider, heal: Heal, on_other_item: bool
) -> None:
    """A live id the database already holds outside the library takes over the membership."""
    tracks = provider.mass.music.tracks
    known_live = ProviderMapping(
        item_id=LIVE_ID, provider_domain="tidal", provider_instance=INSTANCE_ID, in_library=False
    )
    track = _track(STALE_ID, in_library=True)
    other_item = None
    if on_other_item:
        other = _track(LIVE_ID, in_library=False)
        other.name = "Song (Live)"
        other.external_ids = set()
        other_item = await tracks.add_item_to_library(other)
    else:
        track.provider_mappings.add(known_live)
    lib_track = await tracks.add_item_to_library(track)
    assert other_item is None or other_item.item_id != lib_track.item_id

    await heal(provider)

    assert await _tidal_mappings(provider, lib_track.item_id) == {LIVE_ID: True}
    assert await _library_ids(provider) == [lib_track.item_id]


async def test_heal_does_not_give_back_a_membership_taken_meanwhile(
    provider: TidalProvider,
) -> None:
    """A track that leaves the library while its heal runs stays out of it."""
    tracks = provider.mass.music.tracks
    lib_track = await tracks.add_item_to_library(_track(STALE_ID, in_library=True))
    add_provider_mappings = tracks.add_provider_mappings

    async def _add_after_removal(item_id: str | int, mappings: list[ProviderMapping]) -> None:
        await tracks.update_provider_mapping(item_id, INSTANCE_ID, STALE_ID, in_library=False)
        await add_provider_mappings(item_id, mappings)

    with (
        patch.object(provider, "get_track", AsyncMock(return_value=_track(LIVE_ID))),
        patch.object(tracks, "add_provider_mappings", _add_after_removal),
    ):
        await provider._heal_track_mapping(lib_track.item_id, STALE_ID, LIVE_ID)

    assert await _tidal_mappings(provider, lib_track.item_id) == {LIVE_ID: False}
    assert await _library_ids(provider) == []


@pytest.mark.parametrize("other_mapping", OTHER_IN_LIBRARY)
@pytest.mark.parametrize("heal", [_heal_on_playback, _heal_on_replacement])
async def test_heal_outside_library_leaves_live_mapping_outside(
    provider: TidalProvider, heal: Heal, other_mapping: ProviderMapping | None
) -> None:
    """A track not in the library through the replaced id gets a live mapping outside it."""
    lib_track = await _add_outside_library(provider, other_mapping)

    await heal(provider)

    item = await provider.mass.music.tracks.get_library_item(lib_track.item_id)
    live_mapping = next(m for m in item.provider_mappings if m.item_id == LIVE_ID)
    assert live_mapping.in_library is False
    assert await _library_ids(provider) == ([lib_track.item_id] if other_mapping else [])


async def test_track_healed_on_playback_is_removed_under_its_original_id(
    provider: TidalProvider,
) -> None:
    """Removing a track healed on playback also sends the id the Tidal collection stores."""
    await provider.mass.music.tracks.add_item_to_library(_track(STALE_ID, in_library=True))
    await _heal_on_playback(provider)

    with patch.object(provider.api, "write_jsonapi", AsyncMock()) as write:
        assert await provider.library_remove(LIVE_ID, MediaType.TRACK)

    assert [x["id"] for x in write.call_args.args[2]["data"]] == [LIVE_ID, STALE_ID]


@pytest.mark.parametrize("other_mapping", OTHER_IN_LIBRARY)
async def test_playback_heal_outside_library_keeps_no_original_id(
    provider: TidalProvider, other_mapping: ProviderMapping | None
) -> None:
    """A track healed on playback that was not in the collection gets no original id."""
    await _add_outside_library(provider, other_mapping)
    await _heal_on_playback(provider)

    assert await provider.get_collection_original_id(LIVE_ID) is None
