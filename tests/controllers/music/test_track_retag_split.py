"""A file retagged with a new recording id leaves the library track it shared with another file."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ExternalID, MediaType, ProviderFeature, ProviderType
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.provider import ProviderManifest

from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

INSTANCE = "opensubsonic--test"
RECORDING_A = "0c1d2e3f-4a5b-4c6d-9e8f-7a6b5c4d3e22"
RECORDING_B = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c33"


class _FilesStub(MusicProvider):
    """A music provider whose library holds the given files, its own unless told otherwise."""

    def __init__(self, mass: MusicAssistant, streaming: bool, instance: str = INSTANCE) -> None:
        manifest = ProviderManifest(
            type=ProviderType.MUSIC,
            domain="opensubsonic",
            name="OpenSubsonic",
            description="OpenSubsonic",
            codeowners=["@music-assistant"],
        )
        config = ProviderConfig(
            values={},
            type=ProviderType.MUSIC,
            domain="opensubsonic",
            instance_id=instance,
            name="OpenSubsonic",
        )
        self._streaming = streaming
        self.files: dict[str, Track] = {}
        super().__init__(mass, manifest, config)
        self.available = True

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features of the stub."""
        return {ProviderFeature.LIBRARY_TRACKS}

    @property
    def is_streaming_provider(self) -> bool:
        """Return True if the stub plays the part of a streaming service."""
        return self._streaming

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Yield the files in the provider's library."""
        for track in self.files.values():
            yield track

    async def get_track(self, prov_track_id: str) -> Track:
        """Return the track the provider holds for the file."""
        return self.files[prov_track_id]


def _prov_mapping(item_id: str) -> ProviderMapping:
    """Return a mapping on the stub provider."""
    return ProviderMapping(
        item_id=item_id, provider_domain="opensubsonic", provider_instance=INSTANCE
    )


def _file_track(number: int, recording_id: str | None) -> Track:
    """Return the track of a provider file of one album and disc, with the given recording id."""
    artist = ItemMapping(
        media_type=MediaType.ARTIST, item_id="artist", provider=INSTANCE, name="Some Band"
    )
    album = Album(
        item_id="album",
        provider=INSTANCE,
        name="Some Album",
        artists=UniqueList([artist]),
        provider_mappings={_prov_mapping("album")},
    )
    return Track(
        item_id=f"file-{number}",
        provider=INSTANCE,
        name=f"Song {number}",
        duration=200 + number,
        disc_number=1,
        track_number=number,
        artists=UniqueList([artist]),
        album=album,
        external_ids={(ExternalID.MB_RECORDING, recording_id)} if recording_id else set(),
        provider_mappings={_prov_mapping(f"file-{number}")},
    )


async def _sync(mass: MusicAssistant, files: dict[int, str | None]) -> None:
    """Run a track sync of the stub provider, with its library holding the given files."""
    stub = mass.get_provider(INSTANCE, return_unavailable=True)
    assert isinstance(stub, _FilesStub)
    stub.files = {f"file-{number}": _file_track(number, rec) for number, rec in files.items()}
    await set_global_cache_values({"available_providers": {INSTANCE}})
    await stub.sync_library(MediaType.TRACK)


def _file_ids(track: Track) -> set[str]:
    """Return the provider item ids a library track maps to."""
    return {mapping.item_id for mapping in track.provider_mappings}


def _recording_ids(track: Track) -> set[str]:
    """Return the recording ids of a library track."""
    return {value for id_type, value in track.external_ids if id_type == ExternalID.MB_RECORDING}


async def _library_tracks(mass: MusicAssistant) -> list[Track]:
    """Return the full library tracks."""
    return [
        await mass.music.tracks.get_library_item(summary.item_id)
        for summary in await mass.music.tracks.library_items()
    ]


async def _sync_two_files_sharing_a_recording(
    mass: MusicAssistant, streaming: bool = False
) -> Track:
    """Sync two files that carry the same recording id, which the library stores as one track."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming)
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_A})
    tracks = await _library_tracks(mass)
    assert len(tracks) == 1
    assert _file_ids(tracks[0]) == {"file-1", "file-2"}
    return tracks[0]


async def test_sync_splits_a_retagged_file(mass: MusicAssistant) -> None:
    """A file whose recording id changed gets its own track and the other file keeps the old."""
    shared = await _sync_two_files_sharing_a_recording(mass)

    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B})

    tracks = await _library_tracks(mass)
    assert len(tracks) == 2
    by_file = {file_id: track for track in tracks for file_id in _file_ids(track)}
    assert _file_ids(by_file["file-1"]) == {"file-1"}
    assert _recording_ids(by_file["file-1"]) == {RECORDING_A}
    assert by_file["file-1"].item_id == shared.item_id
    assert _file_ids(by_file["file-2"]) == {"file-2"}
    assert _recording_ids(by_file["file-2"]) == {RECORDING_B}
    # the kept file is back at its own position, not at the one the merge stored
    assert by_file["file-1"].track_number == 1
    assert by_file["file-2"].track_number == 2

    # the next sync finds every file on its own track and changes nothing
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B})
    assert {track.item_id for track in await _library_tracks(mass)} == {
        track.item_id for track in tracks
    }


@pytest.mark.parametrize("case", ["same_recording", "streaming_provider", "no_recording"])
async def test_sync_keeps_the_shared_track_whole(
    mass: MusicAssistant, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    """The shared track stays whole unless an own file now carries a different recording id."""
    shared = await _sync_two_files_sharing_a_recording(mass, streaming=case == "streaming_provider")
    recording = {
        "same_recording": RECORDING_A,
        "streaming_provider": RECORDING_B,
        "no_recording": None,
    }[case]

    caplog.set_level(logging.DEBUG)
    await _sync(mass, {1: RECORDING_A, 2: recording})

    assert "Detaching" not in caplog.text
    tracks = await _library_tracks(mass)
    assert len(tracks) == 1
    assert tracks[0].item_id == shared.item_id
    assert _file_ids(tracks[0]) == {"file-1", "file-2"}


async def test_sync_keeps_a_retagged_file_that_has_its_track_alone(mass: MusicAssistant) -> None:
    """A retagged file that is the only file of its track keeps that track."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    await _sync(mass, {1: RECORDING_A})
    (before,) = await _library_tracks(mass)

    await _sync(mass, {1: RECORDING_B})

    (after,) = await _library_tracks(mass)
    assert after.item_id == before.item_id
    assert _file_ids(after) == {"file-1"}


async def test_sync_keeps_a_lone_file_that_shares_its_track_with_a_streaming_match(
    mass: MusicAssistant,
) -> None:
    """A streaming match is no other file: the lone own file keeps its track when retagged."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    mass._providers["spotify--test"] = _FilesStub(mass, streaming=True, instance="spotify--test")
    await _sync(mass, {1: RECORDING_A})
    (before,) = await _library_tracks(mass)
    await mass.music.tracks.set_provider_mappings(
        before.item_id,
        {
            ProviderMapping(
                item_id="spotify-1",
                provider_domain="opensubsonic",
                provider_instance="spotify--test",
            )
        },
    )

    await _sync(mass, {1: RECORDING_B})

    (after,) = await _library_tracks(mass)
    assert after.item_id == before.item_id
    assert _file_ids(after) == {"file-1", "spotify-1"}
