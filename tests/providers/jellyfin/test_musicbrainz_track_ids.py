"""Tests for the MusicBrainz ids that Jellyfin reports for its tracks."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiojellyfin.session import SessionConfiguration
from aiojellyfin.testing import FixtureBuilder
from music_assistant_models.enums import ExternalID, MediaType

from music_assistant.providers.jellyfin import SUPPORTED_FEATURES, JellyfinProvider
from music_assistant.providers.jellyfin.parsers import parse_track

if TYPE_CHECKING:
    from music_assistant_models.media_items import Track

    from music_assistant.mass import MusicAssistant

INSTANCE_ID = "jellyfin_instance_1"
FIXTURES_DIR = Path(__file__).parent / "fixtures"
RAW_TRACK = json.loads((FIXTURES_DIR / "tracks" / "zombie_christmas.json").read_text())
RAW_ALBUM = json.loads((FIXTURES_DIR / "albums" / "this_is_christmas.json").read_text())

RELEASE_TRACK_ID = "17d1019d-d4f4-326c-b4bb-d8aec2607bd7"
RECORDING_ID = "57c24824-a02a-4fb3-a147-ac17aadd8548"
OTHER_RECORDING_ID = "9f3a6f0e-1c55-4d0c-8a43-0f2b7a1d6c11"

STORED_AS_RECORDING = (ExternalID.MB_RECORDING, RELEASE_TRACK_ID)
RELEASE_TRACK = (ExternalID.MB_TRACK, RELEASE_TRACK_ID)
RECORDING = (ExternalID.MB_RECORDING, RECORDING_ID)
OTHER_RECORDING = (ExternalID.MB_RECORDING, OTHER_RECORDING_ID)
ISRC = (ExternalID.ISRC, "USNO19800001")

BOTH_IDS = {"MusicBrainzTrack": RELEASE_TRACK_ID, "MusicBrainzRecording": RECORDING_ID}
# what Jellyfin reports before version 10.11
ONLY_TRACK_ID = {"MusicBrainzTrack": RELEASE_TRACK_ID}

CLIENT = MagicMock(artwork=lambda *_args, **_kwargs: "http://localhost:1234/image")


def _raw_track(provider_ids: dict[str, str], number: int = 0) -> dict[str, Any]:
    """
    Create a track as Jellyfin reports it.

    :param provider_ids: The ids of the track at other services.
    :param number: Number that tells the track apart from others.
    """
    raw_track: dict[str, Any] = copy.deepcopy(RAW_TRACK)
    raw_track["ProviderIds"] = provider_ids
    if number:
        raw_track.update(Id=f"{number:032x}", Name=f"Song {number}", IndexNumber=number)
    return raw_track


async def _make_provider(mass: Any, raw_tracks: list[dict[str, Any]]) -> JellyfinProvider:
    """
    Create a JellyfinProvider for a library that holds the given tracks.

    :param mass: The Music Assistant instance to run on.
    :param raw_tracks: The tracks as Jellyfin reports them.
    """
    config = MagicMock(instance_id=INSTANCE_ID)
    config.get_value = {"log_level": "INFO"}.get
    manifest = MagicMock(type="music", domain="jellyfin")
    provider = JellyfinProvider(mass, manifest, config, SUPPORTED_FEATURES)
    server = FixtureBuilder()
    for item in (RAW_ALBUM, *raw_tracks):
        server.add_json_bytes(json.dumps(item))
    session_config = SessionConfiguration(
        session=MagicMock(),
        url="http://localhost:1234",
        app_name="X",
        app_version="0.0.0",
        device_id="X",
        device_name="localhost",
    )
    provider._client = await server.to_authenticate_by_name()(session_config, "", "")
    provider.available = True
    mass._providers[INSTANCE_ID] = provider
    return provider


async def _store_track(
    provider: JellyfinProvider,
    raw_track: dict[str, Any],
    external_ids: set[tuple[ExternalID, str]],
) -> str:
    """Store a Jellyfin track in the library with the given external ids and return its id."""
    track = _parse(provider, raw_track)
    track.external_ids = external_ids
    for mapping in track.provider_mappings:
        mapping.in_library = True
    return (await provider.mass.music.tracks.add_item_to_library(track)).item_id


def _parse(provider: JellyfinProvider, raw_track: dict[str, Any]) -> Track:
    """Parse a track as the provider does."""
    return parse_track(provider.logger, INSTANCE_ID, provider._client, raw_track)  # type: ignore[arg-type]


async def _sync(provider: JellyfinProvider) -> None:
    """Run a track sync of the Jellyfin library, failing on any item it could not sync."""
    with patch.object(provider, "_handle_sync_item_failure", side_effect=AssertionError):
        await provider.sync_library(MediaType.TRACK)


@pytest.fixture
async def mass(music_mass: MusicAssistant) -> MusicAssistant:
    """Return a library-only instance with a real cache, which a sync writes to."""
    await music_mass.cache._setup_database()
    return music_mass


@pytest.mark.parametrize(
    ("provider_ids", "expected"),
    [
        (BOTH_IDS, {RELEASE_TRACK, RECORDING}),
        (ONLY_TRACK_ID, {RELEASE_TRACK}),
        ({}, set()),
    ],
    ids=["both", "only_track", "none"],
)
def test_ids_are_parsed_as_what_they_are(
    provider_ids: dict[str, str], expected: set[tuple[ExternalID, str]]
) -> None:
    """The release track id is not taken for the id of the recording."""
    track = parse_track(
        logging.getLogger(__name__),
        INSTANCE_ID,
        CLIENT,
        _raw_track(provider_ids),  # type: ignore[arg-type]
    )

    assert track.external_ids == expected


@pytest.mark.parametrize(
    ("invalid_key", "expected"),
    [("MusicBrainzTrack", {RECORDING}), ("MusicBrainzRecording", {RELEASE_TRACK})],
)
def test_invalid_id_is_skipped_with_a_warning(
    caplog: pytest.LogCaptureFixture, invalid_key: str, expected: set[tuple[ExternalID, str]]
) -> None:
    """An invalid id is logged and does not cost the track its other id."""
    track = parse_track(
        logging.getLogger(__name__),
        INSTANCE_ID,
        CLIENT,
        _raw_track(BOTH_IDS | {invalid_key: "not-an-id"}),  # type: ignore[arg-type]
    )

    assert track.external_ids == expected
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "Zombie Christmas" in caplog.text


@pytest.mark.parametrize(
    ("provider_ids", "stored", "expected"),
    [
        (BOTH_IDS, {STORED_AS_RECORDING}, {RELEASE_TRACK, RECORDING}),
        (ONLY_TRACK_ID, {STORED_AS_RECORDING}, {RELEASE_TRACK}),
        (
            ONLY_TRACK_ID,
            {STORED_AS_RECORDING, OTHER_RECORDING, ISRC},
            {RELEASE_TRACK, OTHER_RECORDING, ISRC},
        ),
    ],
    ids=["both", "only_track", "keeps_other_ids"],
)
async def test_sync_corrects_stored_recording_id(
    mass: MusicAssistant,
    provider_ids: dict[str, str],
    stored: set[tuple[ExternalID, str]],
    expected: set[tuple[ExternalID, str]],
) -> None:
    """A sync leaves a stored track with the ids Jellyfin reports, and does so once."""
    raw_track = _raw_track(provider_ids)
    provider = await _make_provider(mass, [raw_track])
    db_id = await _store_track(provider, raw_track, stored)

    await _sync(provider)

    library_track = await mass.music.tracks.get_library_item(db_id)
    assert library_track.external_ids == expected
    with patch.object(mass.music.tracks, "set_external_ids", AsyncMock()) as set_external_ids:
        await _sync(provider)
    set_external_ids.assert_not_awaited()


async def test_sync_corrects_every_track_of_a_large_library(mass: MusicAssistant) -> None:
    """Both the first and the last track of a library larger than one page are corrected."""
    raw_tracks = [
        _raw_track({"MusicBrainzTrack": f"{number:08x}-0000-4000-8000-000000000000"}, number)
        for number in range(1, 102)
    ]
    provider = await _make_provider(mass, raw_tracks)
    db_ids = {}
    for raw_track in (raw_tracks[0], raw_tracks[-1]):
        release_track_id = raw_track["ProviderIds"]["MusicBrainzTrack"]
        db_ids[release_track_id] = await _store_track(
            provider, raw_track, {(ExternalID.MB_RECORDING, release_track_id)}
        )

    await _sync(provider)

    for release_track_id, db_id in db_ids.items():
        library_track = await mass.music.tracks.get_library_item(db_id)
        assert library_track.external_ids == {(ExternalID.MB_TRACK, release_track_id)}


async def test_browsing_does_not_correct_the_library(mass: MusicAssistant) -> None:
    """Listing the tracks outside a sync leaves the library as it is."""
    raw_track = _raw_track(BOTH_IDS)
    provider = await _make_provider(mass, [raw_track])
    db_id = await _store_track(provider, raw_track, {STORED_AS_RECORDING})

    listed = [track async for track in provider.get_library_tracks()]

    assert [track.external_ids for track in listed] == [{RELEASE_TRACK, RECORDING}]
    library_track = await mass.music.tracks.get_library_item(db_id)
    assert library_track.external_ids == {STORED_AS_RECORDING}
