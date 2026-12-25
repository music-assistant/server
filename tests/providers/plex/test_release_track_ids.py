"""Tests for the MusicBrainz release track ids that Plex reports for its tracks."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import ExternalID, MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.helpers.compare import compare_track
from music_assistant.providers.plex import PlexProvider
from music_assistant.providers.plex.helpers import SUPPORTED_FEATURES

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

INSTANCE_ID = "plex_instance_1"
TRACK_KEY = "/library/metadata/1"
ALBUM_KEY = "/library/metadata/100"
ARTIST_KEY = "/library/metadata/10"
# MusicBrainz knows this release track ("Pulses") as this recording
RELEASE_TRACK_ID = "db0bdc38-8567-4371-b573-b322dcbd1218"
RECORDING_ID = "57c24824-a02a-4fb3-a147-ac17aadd8548"

STORED_AS_RECORDING = (ExternalID.MB_RECORDING, RELEASE_TRACK_ID)
STORED_AS_RELEASE_TRACK = (ExternalID.MB_TRACK, RELEASE_TRACK_ID)
RECORDING = (ExternalID.MB_RECORDING, RECORDING_ID)
ISRC = (ExternalID.ISRC, "USNO19800001")

# what another source knows of the same track
OTHER_SOURCES = pytest.mark.parametrize(
    ("domain", "external_ids"),
    [
        ("filesystem_local", {RECORDING, STORED_AS_RELEASE_TRACK}),
        ("apple_music", {RECORDING}),
    ],
)


def _plex_track() -> SimpleNamespace:
    """Create a Plex track that reports its MusicBrainz id."""
    guid = SimpleNamespace(attrib={"id": f"mbid://{RELEASE_TRACK_ID}"})
    return SimpleNamespace(
        key=TRACK_KEY,
        ratingKey=1,
        title="Pulses",
        originalTitle=None,
        grandparentKey=ARTIST_KEY,
        grandparentTitle="Steve Reich",
        parentKey=ALBUM_KEY,
        parentTitle="Music for 18 Musicians",
        parentIndex=1,
        trackNumber=1,
        duration=326840,
        genres=[],
        moods=[],
        media=[SimpleNamespace(container="flac")],
        getWebURL=lambda _baseurl: "http://plex/1",
        firstAttr=lambda *_attrs: None,
        _data=SimpleNamespace(attrib={}, findall=lambda _tag: [guid]),
    )


def _make_provider(mass: Any) -> Any:
    """
    Create a PlexProvider for a library that holds the one track.

    :param mass: The Music Assistant instance to run on.
    """
    config = MagicMock(instance_id=INSTANCE_ID)
    config.get_value = {"log_level": "INFO"}.get
    manifest = MagicMock(type="music", domain="plex")
    provider = PlexProvider(mass, manifest, config, SUPPORTED_FEATURES)
    provider._baseurl = "http://localhost:32400"
    provider._plex_library = MagicMock()
    provider._plex_library.searchTracks = lambda container_start, **_kwargs: (
        [] if container_start else [_plex_track()]
    )
    provider.get_myplex_account_and_refresh_token = AsyncMock()  # type: ignore[method-assign]
    return provider


def _track(domain: str, item_id: str, external_ids: set[tuple[ExternalID, str]]) -> Track:
    """
    Create the track as a source lists it.

    :param domain: Domain of the source.
    :param item_id: Id of the track on that source.
    :param external_ids: The external ids the source knows of the track.
    """
    instance_id = INSTANCE_ID if domain == "plex" else domain

    def mapping(prov_item_id: str) -> set[ProviderMapping]:
        return {
            ProviderMapping(
                item_id=prov_item_id,
                provider_domain=domain,
                provider_instance=instance_id,
                in_library=True,
            )
        }

    artist = Artist(
        item_id=ARTIST_KEY,
        provider=instance_id,
        name="Steve Reich",
        provider_mappings=mapping(ARTIST_KEY),
    )
    artists: UniqueList[Artist | ItemMapping] = UniqueList([artist])
    return Track(
        item_id=item_id,
        provider=instance_id,
        name="Pulses",
        duration=326,
        artists=artists,
        album=Album(
            item_id=ALBUM_KEY,
            provider=instance_id,
            name="Music for 18 Musicians",
            artists=artists,
            provider_mappings=mapping(ALBUM_KEY),
        ),
        disc_number=1,
        track_number=1,
        external_ids=external_ids,
        provider_mappings=mapping(item_id),
    )


async def _add_plex_track(mass: MusicAssistant, external_ids: set[tuple[ExternalID, str]]) -> str:
    """Store the Plex track in the library with the given external ids and return its id."""
    track = await mass.music.tracks.add_item_to_library(_track("plex", TRACK_KEY, external_ids))
    return track.item_id


async def _sync(mass: MusicAssistant) -> None:
    """Run a track sync of the Plex library, failing on any item it could not sync."""
    provider = _make_provider(mass)
    with patch.object(provider, "_handle_sync_item_failure", side_effect=AssertionError):
        await provider.sync_library(MediaType.TRACK)


@pytest.fixture
async def mass(music_mass: MusicAssistant) -> MusicAssistant:
    """Return a library-only instance with a real cache, which a sync writes to."""
    await music_mass.cache._setup_database()
    return music_mass


async def test_plex_id_is_parsed_as_release_track_id() -> None:
    """The MusicBrainz id Plex reports for a track says nothing about its recording."""
    track = await _make_provider(MagicMock())._parse_track(_plex_track())

    assert track.external_ids == {STORED_AS_RELEASE_TRACK}
    assert track.mbid is None


@OTHER_SOURCES
async def test_plex_track_matches_other_source(
    domain: str, external_ids: set[tuple[ExternalID, str]]
) -> None:
    """A track from Plex matches the same track of a source that knows its recording."""
    plex_track = await _make_provider(MagicMock())._parse_track(_plex_track())

    assert compare_track(_track(domain, "other", external_ids), plex_track)


async def test_sync_corrects_stored_recording_id(mass: MusicAssistant) -> None:
    """A sync takes a release track id stored as recording id away, and nothing else."""
    db_id = await _add_plex_track(mass, {STORED_AS_RECORDING, RECORDING, ISRC})

    await _sync(mass)

    library_track = await mass.music.tracks.get_library_item(db_id)
    assert library_track.external_ids == {STORED_AS_RELEASE_TRACK, RECORDING, ISRC}


async def test_second_sync_writes_no_external_ids(mass: MusicAssistant) -> None:
    """Once corrected, a track is left alone by the next sync."""
    db_id = await _add_plex_track(mass, {STORED_AS_RECORDING})
    await _sync(mass)

    with patch.object(mass.music.tracks, "set_external_ids", AsyncMock()) as set_external_ids:
        await _sync(mass)

    set_external_ids.assert_not_awaited()
    library_track = await mass.music.tracks.get_library_item(db_id)
    assert library_track.external_ids == {STORED_AS_RELEASE_TRACK}


async def test_sync_keeps_recording_id_of_another_track(mass: MusicAssistant) -> None:
    """The id Plex reports for one track is not taken away from a different track."""
    other = await mass.music.tracks.add_item_to_library(
        _track("plex", "/library/metadata/2", {STORED_AS_RECORDING})
    )

    await mass.music.tracks.correct_recording_ids(
        [_track("plex", TRACK_KEY, {STORED_AS_RELEASE_TRACK})]
    )

    library_track = await mass.music.tracks.get_library_item(other.item_id)
    assert library_track.external_ids == {STORED_AS_RECORDING}


async def test_browsing_does_not_correct_the_library(mass: MusicAssistant) -> None:
    """Listing the tracks outside a sync leaves the library as it is."""
    db_id = await _add_plex_track(mass, {STORED_AS_RECORDING})

    assert [track.item_id async for track in _make_provider(mass).get_library_tracks()]

    library_track = await mass.music.tracks.get_library_item(db_id)
    assert library_track.external_ids == {STORED_AS_RECORDING}


@OTHER_SOURCES
async def test_split_pair_is_merged_after_the_sync(
    mass: MusicAssistant, domain: str, external_ids: set[tuple[ExternalID, str]]
) -> None:
    """A track that was stored twice is merged by the duplicate check that follows a sync."""
    db_id = await _add_plex_track(mass, {STORED_AS_RECORDING})
    other = await mass.music.tracks.add_item_to_library(_track(domain, "other", external_ids))
    assert other.item_id != db_id
    await mass.music._reconcile_duplicate_tracks()
    assert await mass.music.tracks.get_library_item(other.item_id)

    await _sync(mass)
    mass.music._set_track_reconciliation_state((0, 0), False)
    await mass.music._reconcile_duplicate_tracks()

    library_track = await mass.music.tracks.get_library_item(db_id)
    assert {x.provider_domain for x in library_track.provider_mappings} == {"plex", domain}
    assert library_track.external_ids == external_ids | {STORED_AS_RELEASE_TRACK}
    with pytest.raises(MediaNotFoundError):
        await mass.music.tracks.get_library_item(other.item_id)
