"""A file retagged with a new recording id leaves the library track it shared with another file."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ExternalID, MediaType, ProviderFeature, ProviderType
from music_assistant_models.errors import MediaNotFoundError, ResourceTemporarilyUnavailable
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import (
    DB_TABLE_EXTERNAL_ID_LOOKUP,
)
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

INSTANCE = "opensubsonic--test"
RECORDING_A = "0c1d2e3f-4a5b-4c6d-9e8f-7a6b5c4d3e22"
RECORDING_B = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c33"
RECORDING_C = "5b6c7d8e-1f2a-4b3c-9d4e-6f7a8b9c0d44"


class _FilesStub(MusicProvider):
    """A music provider whose library holds the given files, its own unless told otherwise."""

    def __init__(self, mass: MusicAssistant, streaming: bool, instance: str = INSTANCE) -> None:
        domain = instance.split("--", maxsplit=1)[0]
        manifest = ProviderManifest(
            type=ProviderType.MUSIC,
            domain=domain,
            name="OpenSubsonic",
            description="OpenSubsonic",
            codeowners=["@music-assistant"],
        )
        config = ProviderConfig(
            values={},
            type=ProviderType.MUSIC,
            domain=domain,
            instance_id=instance,
            name="OpenSubsonic",
        )
        self._streaming = streaming
        self.files: dict[str, Track] = {}
        self.get_track_error: Exception | None = None
        self.get_track_calls = 0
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
        self.get_track_calls += 1
        if self.get_track_error:
            raise self.get_track_error
        return self.files[prov_track_id]

    async def get_album(self, prov_album_id: str) -> Album:
        """Return the album the provider holds for its files."""
        return next(
            x.album
            for x in self.files.values()
            if isinstance(x.album, Album) and x.album.item_id == prov_album_id
        )


def _prov_mapping(item_id: str, instance: str = INSTANCE) -> ProviderMapping:
    """Return a mapping on the stub provider."""
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance.split("--", maxsplit=1)[0],
        provider_instance=instance,
    )


def _file_track(
    number: int,
    recording_id: str | None,
    album_id: str = "album",
    instance: str = INSTANCE,
    artist_name: str = "Some Band",
) -> Track:
    """Return the track of a provider file of the given album, with the given recording id."""
    artist = ItemMapping(
        media_type=MediaType.ARTIST, item_id=artist_name, provider=instance, name=artist_name
    )
    album = Album(
        item_id=album_id,
        provider=instance,
        name=f"Some {album_id}",
        artists=UniqueList([artist]),
        provider_mappings={_prov_mapping(album_id, instance)},
    )
    return Track(
        item_id=f"file-{number}",
        provider=instance,
        name=f"Song {number}",
        duration=200 + number,
        disc_number=1,
        track_number=number,
        artists=UniqueList([artist]),
        album=album,
        external_ids={(ExternalID.MB_RECORDING, recording_id)} if recording_id else set(),
        provider_mappings={_prov_mapping(f"file-{number}", instance)},
    )


async def _sync(
    mass: MusicAssistant,
    files: dict[int, str | None],
    albums: dict[int, str] | None = None,
    instance: str = INSTANCE,
    artists: dict[int, str] | None = None,
) -> None:
    """Run a track sync of the stub provider, with its library holding the given files."""
    stub = mass.get_provider(instance, return_unavailable=True)
    assert isinstance(stub, _FilesStub)
    stub.files = {
        f"file-{number}": _file_track(
            number,
            rec,
            (albums or {}).get(number, "album"),
            instance,
            (artists or {}).get(number, "Some Band"),
        )
        for number, rec in files.items()
    }
    await set_global_cache_values({"available_providers": set(mass._providers)})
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


@pytest.mark.parametrize("files", [(1,), (1, 2)])
async def test_sync_keeps_the_track_when_no_file_has_its_recording(
    mass: MusicAssistant, files: tuple[int, ...]
) -> None:
    """A lone file, or copies that all got the same new recording id, keep their track."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    await _sync(mass, dict.fromkeys(files, RECORDING_A))
    (before,) = await _library_tracks(mass)

    await _sync(mass, dict.fromkeys(files, RECORDING_B))

    (after,) = await _library_tracks(mass)
    assert after.item_id == before.item_id
    assert _file_ids(after) == {f"file-{number}" for number in files}


async def test_sync_keeps_the_track_while_another_server_has_the_old_tags(
    mass: MusicAssistant,
) -> None:
    """The same file on two servers stays one track when one of them reads its new tags later."""
    second = "plex--test"
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    mass._providers[second] = _FilesStub(mass, streaming=False, instance=second)
    for first_recording, second_recording in (
        (RECORDING_A, RECORDING_A),
        (RECORDING_B, RECORDING_A),
        (RECORDING_B, RECORDING_B),
    ):
        await _sync(mass, {1: first_recording})
        await _sync(mass, {1: second_recording}, instance=second)

        (track,) = await _library_tracks(mass)
        assert {x.provider_instance for x in track.provider_mappings} == {INSTANCE, second}


async def test_sync_splits_the_files_of_a_server_that_reads_the_new_tags_later(
    mass: MusicAssistant,
) -> None:
    """The retagged file of each server ends up on the same new track."""
    servers = (INSTANCE, "plex--test")
    for instance in servers:
        mass._providers[instance] = _FilesStub(mass, streaming=False, instance=instance)
        await _sync(mass, {1: RECORDING_A, 2: RECORDING_A}, instance=instance)

    for recording in (RECORDING_A, RECORDING_B):
        await _sync(mass, {1: RECORDING_A, 2: RECORDING_B})
        await _sync(mass, {1: RECORDING_A, 2: recording}, instance=servers[1])

    tracks = await _library_tracks(mass)
    assert [_recording_ids(track) for track in tracks] == [{RECORDING_A}, {RECORDING_B}]
    assert [
        {(x.provider_instance, x.item_id) for x in track.provider_mappings} for track in tracks
    ] == [{(x, "file-1") for x in servers}, {(x, "file-2") for x in servers}]


async def test_sync_splits_a_retagged_file_that_two_accounts_see(mass: MusicAssistant) -> None:
    """A retagged file leaves the shared track for every account on the same server."""
    accounts = (INSTANCE, "opensubsonic--second")
    for instance in accounts:
        mass._providers[instance] = _FilesStub(mass, streaming=False, instance=instance)
    for recording in (RECORDING_A, RECORDING_B):
        files = {1: RECORDING_A, 2: recording}
        for instance in accounts:
            # the server has the same files for every account, also before that one syncs
            stub = mass.get_provider(instance)
            assert isinstance(stub, _FilesStub)
            stub.files = {
                f"file-{n}": _file_track(n, x, instance=instance) for n, x in files.items()
            }
        for instance in accounts:
            await _sync(mass, dict(files), instance=instance)

    tracks = await _library_tracks(mass)
    assert [_recording_ids(track) for track in tracks] == [{RECORDING_A}, {RECORDING_B}]
    assert [
        {(x.provider_instance, x.item_id) for x in track.provider_mappings} for track in tracks
    ] == [{(x, "file-1") for x in accounts}, {(x, "file-2") for x in accounts}]


async def test_sync_splits_later_when_the_other_file_can_not_be_read(
    mass: MusicAssistant,
) -> None:
    """The retagged file stays in the library until the provider can return the other file."""
    shared = await _sync_two_files_sharing_a_recording(mass)
    stub = mass.get_provider(INSTANCE, return_unavailable=True)
    assert isinstance(stub, _FilesStub)

    stub.get_track_error = ResourceTemporarilyUnavailable("timeout")
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B})
    (track,) = await _library_tracks(mass)
    assert track.item_id == shared.item_id
    assert _file_ids(track) == {"file-1", "file-2"}

    stub.get_track_error = None
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B})
    assert [_file_ids(track) for track in await _library_tracks(mass)] == [{"file-1"}, {"file-2"}]


async def test_sync_does_not_split_off_a_file_whose_other_file_is_gone(
    mass: MusicAssistant,
) -> None:
    """A retagged file keeps the track when the provider no longer has the other file."""
    shared = await _sync_two_files_sharing_a_recording(mass)
    stub = mass.get_provider(INSTANCE, return_unavailable=True)
    assert isinstance(stub, _FilesStub)

    stub.get_track_error = MediaNotFoundError("gone")
    await _sync(mass, {2: RECORDING_B})

    (track,) = await _library_tracks(mass)
    assert track.item_id == shared.item_id
    assert "file-2" in _file_ids(track)


@pytest.mark.parametrize("other_source", ["streaming match", "second account", "third file"])
async def test_sync_restores_the_details_of_the_other_file(
    mass: MusicAssistant, other_source: str
) -> None:
    """After the split the shared track has the details of its own file, with all its sources."""
    second = "spotify--test" if other_source == "streaming match" else "opensubsonic--second"
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    mass._providers[second] = _FilesStub(mass, other_source == "streaming match", instance=second)
    # the retagged file is the first one synced, so the shared track gets its details
    recordings: dict[int, str | None] = {2: RECORDING_A, 1: RECORDING_A}
    if other_source == "third file":
        recordings[3] = RECORDING_A
    await _sync(mass, recordings, artists={2: "Other Band"})
    if other_source != "third file":
        await _sync(mass, {1: RECORDING_A}, instance=second)
    (shared,) = await _library_tracks(mass)
    assert (shared.name, shared.duration) == ("Song 2", 202)
    sources = {(x.provider_instance, x.item_id) for x in shared.provider_mappings}
    assert len(sources) == 3

    await _sync(mass, {**recordings, 2: RECORDING_B}, artists={2: "Other Band"})

    by_id = {track.item_id: track for track in await _library_tracks(mass)}
    assert len(by_id) == 2
    kept = by_id.pop(shared.item_id)
    assert (kept.name, kept.duration) == ("Song 1", 201)
    assert [artist.name for artist in kept.artists] == ["Some Band"]
    assert _recording_ids(kept) == {RECORDING_A}
    assert {(x.provider_instance, x.item_id) for x in kept.provider_mappings} == sources - {
        (INSTANCE, "file-2")
    }
    assert all(x.in_library for x in kept.provider_mappings)
    (split,) = by_id.values()
    assert (split.name, split.duration) == ("Song 2", 202)
    assert [artist.name for artist in split.artists] == ["Other Band"]


async def test_sync_keeps_the_shared_track_when_only_the_id_format_differs(
    mass: MusicAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A recording id stored in an older format is still the same recording."""
    shared = await _sync_two_files_sharing_a_recording(mass)
    await mass.music.database.update(
        DB_TABLE_EXTERNAL_ID_LOOKUP,
        {
            "media_type": MediaType.TRACK.value,
            "item_id": int(shared.item_id),
            "external_id_type": ExternalID.MB_RECORDING.value,
        },
        {"external_id": f"{{{RECORDING_A.upper()}}}"},
    )

    caplog.set_level(logging.DEBUG)
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_A})

    assert "Detaching" not in caplog.text
    (track,) = await _library_tracks(mass)
    assert track.item_id == shared.item_id
    assert _file_ids(track) == {"file-1", "file-2"}

    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B})
    assert [_file_ids(track) for track in await _library_tracks(mass)] == [{"file-1"}, {"file-2"}]
