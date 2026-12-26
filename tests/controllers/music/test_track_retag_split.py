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
    DB_TABLE_FAVORITES,
    DB_TABLE_TRACKS,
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


async def _album_names(mass: MusicAssistant, track: Track) -> set[str]:
    """Return the names of the albums a library track is stored on."""
    albums = await mass.music.tracks.get_library_track_albums(track.item_id, in_library_only=False)
    return {album.name for album in albums}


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
    assert _recording_ids(after) == {RECORDING_B}


async def test_sync_keeps_a_lone_file_that_shares_its_track_with_a_streaming_match(
    mass: MusicAssistant,
) -> None:
    """A streaming match is no other file: the lone own file keeps its track when retagged."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    spotify = _FilesStub(mass, streaming=True, instance="spotify--test")
    spotify.files = {"spotify-1": _file_track(1, RECORDING_A, instance="spotify--test")}
    mass._providers["spotify--test"] = spotify
    await _sync(mass, {1: RECORDING_A})
    (before,) = await _library_tracks(mass)
    await mass.music.tracks.set_provider_mappings(
        before.item_id,
        {
            ProviderMapping(
                item_id="spotify-1",
                provider_domain="spotify",
                provider_instance="spotify--test",
            )
        },
    )

    await _sync(mass, {1: RECORDING_B})

    (after,) = await _library_tracks(mass)
    assert after.item_id == before.item_id
    assert _file_ids(after) == {"file-1", "spotify-1"}
    assert _recording_ids(after) == {RECORDING_B}
    # the match is not needed to take on the new id
    assert spotify.get_track_calls == 0


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
async def test_sync_keeps_the_tracks_of_two_files_that_swap_their_recordings(
    mass: MusicAssistant, order: tuple[int, int]
) -> None:
    """Two files that swap their recording ids each keep their own track and favorite."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B})
    before = {file: x.item_id for x in await _library_tracks(mass) for file in _file_ids(x)}
    assert len(set(before.values())) == 2
    for file, user in (("file-1", "user-1"), ("file-2", "user-2")):
        await mass.music.favorites.set(MediaType.TRACK, int(before[file]), True, [user])

    swapped = {1: RECORDING_B, 2: RECORDING_A}
    for _ in range(2):
        await _sync(mass, {number: swapped[number] for number in order})

        tracks = await _library_tracks(mass)
        assert {file: x.item_id for x in tracks for file in _file_ids(x)} == before
        recordings = {file: _recording_ids(x) for x in tracks for file in _file_ids(x)}
        assert recordings == {"file-1": {RECORDING_B}, "file-2": {RECORDING_A}}
        favorites = await mass.music.database.get_rows(DB_TABLE_FAVORITES)
        assert {row["user_id"]: row["item_id"] for row in favorites} == {
            "user-1": int(before["file-1"]),
            "user-2": int(before["file-2"]),
        }


async def test_sync_keeps_copies_together_that_all_got_the_same_new_recording(
    mass: MusicAssistant,
) -> None:
    """Copies that all carry the same new recording id stay one track."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    await _sync(mass, dict.fromkeys((1, 2, 3), RECORDING_A))
    (shared,) = await _library_tracks(mass)

    await _sync(mass, dict.fromkeys((1, 2, 3), RECORDING_B))

    (track,) = await _library_tracks(mass)
    assert track.item_id == shared.item_id
    assert _file_ids(track) == {"file-1", "file-2", "file-3"}
    assert _recording_ids(track) == {RECORDING_B}

    # the track took on the new id, so the next sync has nothing to look up
    stub = mass.get_provider(INSTANCE, return_unavailable=True)
    assert isinstance(stub, _FilesStub)
    stub.get_track_calls = 0
    await _sync(mass, dict.fromkeys((1, 2, 3), RECORDING_B))
    assert stub.get_track_calls == 0


async def test_sync_splits_files_that_all_got_another_recording(mass: MusicAssistant) -> None:
    """Files retagged to different new recording ids each get their own track."""
    shared = await _sync_two_files_sharing_a_recording(mass)

    await _sync(mass, {1: RECORDING_B, 2: RECORDING_C})

    by_file = {
        file_id: track for track in await _library_tracks(mass) for file_id in _file_ids(track)
    }
    assert _file_ids(by_file["file-1"]) == {"file-1"}
    assert _recording_ids(by_file["file-1"]) == {RECORDING_B}
    assert by_file["file-1"].item_id == shared.item_id
    assert _file_ids(by_file["file-2"]) == {"file-2"}
    assert _recording_ids(by_file["file-2"]) == {RECORDING_C}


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


@pytest.mark.parametrize("new_album", ["compilation", "other compilation"])
async def test_sync_splits_the_albums_of_a_retagged_file(
    mass: MusicAssistant, new_album: str
) -> None:
    """After the split each track is only on the album of its own file."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_A}, {2: "compilation"})
    (shared,) = await _library_tracks(mass)
    assert await _album_names(mass, shared) == {"Some album", "Some compilation"}

    # the file may move to another album in the same retag
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B}, {2: new_album})

    albums_by_file = {
        file_id: await _album_names(mass, track)
        for track in await _library_tracks(mass)
        for file_id in _file_ids(track)
    }
    assert albums_by_file == {"file-1": {"Some album"}, "file-2": {f"Some {new_album}"}}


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


@pytest.mark.parametrize("match_album", ["album", "compilation", "single"])
async def test_sync_keeps_the_album_of_a_streaming_match(
    mass: MusicAssistant, match_album: str
) -> None:
    """The shared track leaves the retagged file's album unless its streaming match is on it."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    mass._providers["spotify--test"] = _FilesStub(mass, streaming=True, instance="spotify--test")
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_A}, {2: "compilation"})
    await _sync(mass, {1: RECORDING_A}, {1: match_album}, instance="spotify--test")
    (shared,) = await _library_tracks(mass)
    assert await _album_names(mass, shared) == {
        "Some album",
        "Some compilation",
        f"Some {match_album}",
    }

    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B}, {2: "compilation"})

    kept = await mass.music.tracks.get_library_item(shared.item_id)
    assert {x.provider_instance for x in kept.provider_mappings} == {INSTANCE, "spotify--test"}
    assert await _album_names(mass, kept) == {"Some album", f"Some {match_album}"}


@pytest.mark.parametrize("match_album", ["album", "compilation"])
async def test_sync_splits_while_the_streaming_match_can_not_be_read(
    mass: MusicAssistant, match_album: str
) -> None:
    """The file is split off, and an album stays while the unreadable match may be on it."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    spotify = _FilesStub(mass, streaming=True, instance="spotify--test")
    mass._providers["spotify--test"] = spotify
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_A}, {2: "compilation"})
    await _sync(mass, {1: RECORDING_A}, {1: match_album}, instance="spotify--test")
    (shared,) = await _library_tracks(mass)

    spotify.available = False
    spotify.get_track_error = ResourceTemporarilyUnavailable("timeout")
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_B}, {2: "compilation"})

    by_id = {track.item_id: track for track in await _library_tracks(mass)}
    assert len(by_id) == 2
    kept = by_id.pop(shared.item_id)
    assert {(x.provider_instance, x.item_id) for x in kept.provider_mappings} == {
        (INSTANCE, "file-1"),
        ("spotify--test", "file-1"),
    }
    assert await _album_names(mass, kept) == {"Some album", f"Some {match_album}"}
    (split,) = by_id.values()
    assert _file_ids(split) == {"file-2"}


@pytest.mark.parametrize("copies", [1, 2])
async def test_sync_joins_a_copy_that_reports_the_new_recording_later(
    mass: MusicAssistant, copies: int
) -> None:
    """A song is in the library once when two servers report its new recording one after another."""
    # another domain, so that the servers do not count as two accounts that see one file
    second = "plex--test"
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    mass._providers[second] = _FilesStub(mass, streaming=False, instance=second)
    on_second: dict[int, str | None] = dict.fromkeys(range(1, copies + 1), RECORDING_A)
    await _sync(mass, {1: RECORDING_A})
    await _sync(mass, on_second, instance=second)
    assert len(await _library_tracks(mass)) == 1

    # the first server sees the retag before the second one does
    await _sync(mass, {1: RECORDING_B})
    assert len(await _library_tracks(mass)) == 2
    for _ in range(2):
        await _sync(mass, dict.fromkeys(on_second, RECORDING_B), instance=second)
        (joined,) = await _library_tracks(mass)
        assert _recording_ids(joined) == {RECORDING_B}
        assert {(x.provider_instance, x.item_id) for x in joined.provider_mappings} == {
            (INSTANCE, "file-1"),
            *((second, f"file-{number}") for number in on_second),
        }


async def test_sync_joins_a_track_whose_file_has_no_recording_id(mass: MusicAssistant) -> None:
    """A retagged file joins a track that has the id from AcoustID and not from its own file."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    await _sync(mass, {1: RECORDING_A, 2: None})
    identified = next(x for x in await _library_tracks(mass) if "file-2" in _file_ids(x))
    await mass.music.tracks.set_external_ids(
        identified.item_id, {(ExternalID.MB_RECORDING, RECORDING_B)}
    )

    for _ in range(2):
        await _sync(mass, {1: RECORDING_B, 2: None})
        (joined,) = await _library_tracks(mass)
        assert joined.item_id == identified.item_id
        assert _file_ids(joined) == {"file-1", "file-2"}
        assert _recording_ids(joined) == {RECORDING_B}


async def test_sync_joins_two_files_of_one_track_to_different_tracks(mass: MusicAssistant) -> None:
    """Two files of one track that get the recordings of two other tracks each join theirs."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    others: dict[int, str | None] = {3: RECORDING_B, 4: RECORDING_C}
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_A, **others})
    assert len(await _library_tracks(mass)) == 3

    for _ in range(2):
        await _sync(mass, {1: RECORDING_B, 2: RECORDING_C, **others})
        assert [
            (_recording_ids(track), _file_ids(track)) for track in await _library_tracks(mass)
        ] == [({RECORDING_B}, {"file-1", "file-3"}), ({RECORDING_C}, {"file-2", "file-4"})]


async def test_sync_joins_without_the_details_of_the_old_recording(mass: MusicAssistant) -> None:
    """A lone file that joins another track does not bring its old artist and album along."""
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    await _sync(mass, {1: RECORDING_A, 3: RECORDING_B}, {1: "wrong"}, artists={1: "Other Band"})
    old = next(x for x in await _library_tracks(mass) if "file-1" in _file_ids(x))
    await mass.music.favorites.set(MediaType.TRACK, int(old.item_id), True, ["user-a"])

    await _sync(mass, dict.fromkeys((1, 3), RECORDING_B))

    (joined,) = await _library_tracks(mass)
    assert _file_ids(joined) == {"file-1", "file-3"}
    assert _recording_ids(joined) == {RECORDING_B}
    assert [artist.name for artist in joined.artists] == ["Some Band"]
    assert await _album_names(mass, joined) == {"Some album"}
    favorites = await mass.music.database.get_rows(DB_TABLE_FAVORITES, {"user_id": "user-a"})
    assert [row["item_id"] for row in favorites] == [int(joined.item_id)]


@pytest.mark.parametrize(
    "other_source", ["saved streaming track", "saved in one of two accounts", "unloaded provider"]
)
async def test_sync_joins_only_the_retagged_file(mass: MusicAssistant, other_source: str) -> None:
    """The other sources of the old track do not move along to the track the file joins."""
    streaming = other_source != "unloaded provider"
    second = "spotify--test" if streaming else "plex--test"
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    mass._providers[second] = _FilesStub(mass, streaming, instance=second)
    # the retagged file is the first one synced, so the old track gets its details
    artists = {1: "Other Band"}
    await _sync(mass, {1: RECORDING_A}, artists=artists)
    await _sync(mass, {2: RECORDING_A}, instance=second)
    await _sync(mass, {1: RECORDING_A, 3: RECORDING_B}, artists=artists)
    assert len(await _library_tracks(mass)) == 2
    if other_source == "unloaded provider":
        del mass._providers[second]
    if other_source == "saved in one of two accounts":
        shared = next(x for x in await _library_tracks(mass) if "file-1" in _file_ids(x))
        mapping = _prov_mapping("file-2", "spotify--other")
        mapping.in_library = False
        await mass.music.tracks.add_provider_mappings(shared.item_id, [mapping])

    await _sync(mass, dict.fromkeys((1, 3), RECORDING_B), artists=artists)

    by_recording = {
        recording: track
        for track in await _library_tracks(mass)
        for recording in _recording_ids(track)
    }
    assert {recording: _file_ids(track) for recording, track in by_recording.items()} == {
        RECORDING_A: {"file-2"},
        RECORDING_B: {"file-1", "file-3"},
    }
    if other_source != "unloaded provider":
        old = by_recording[RECORDING_A]
        assert (old.name, old.duration) == ("Song 2", 202)
        assert [artist.name for artist in old.artists] == ["Some Band"]


@pytest.mark.parametrize("left_behind", ["unsaved match", "deleted file"])
async def test_sync_joins_with_the_favorite_and_the_albums_of_every_copy(
    mass: MusicAssistant, left_behind: str
) -> None:
    """Copies that join another track bring their albums, the favorite and the play count along."""
    second = "spotify--test" if left_behind == "unsaved match" else "plex--test"
    mass._providers[INSTANCE] = _FilesStub(mass, streaming=False)
    other = _FilesStub(mass, streaming=left_behind == "unsaved match", instance=second)
    mass._providers[second] = other
    albums = {2: "compilation"}
    await _sync(mass, {1: RECORDING_A, 2: RECORDING_A, 3: RECORDING_B}, albums)
    old = next(x for x in await _library_tracks(mass) if "file-1" in _file_ids(x))
    if left_behind == "unsaved match":
        other.files = {"file-4": _file_track(4, RECORDING_A, "single", second)}
    else:
        other.get_track_error = MediaNotFoundError("deleted")
    mapping = _prov_mapping("file-4", second)
    mapping.in_library = left_behind == "deleted file"
    await mass.music.tracks.add_provider_mappings(old.item_id, [mapping])
    await mass.music.favorites.set(MediaType.TRACK, int(old.item_id), True, ["user-a"])
    await mass.music.database.update(
        DB_TABLE_TRACKS, {"item_id": int(old.item_id)}, {"play_count": 7}
    )

    for _ in range(2):
        await _sync(mass, dict.fromkeys((1, 2, 3), RECORDING_B), albums)

        (joined,) = await _library_tracks(mass)
        assert _file_ids(joined) == {"file-1", "file-2", "file-3"}
        assert await _album_names(mass, joined) == {"Some album", "Some compilation"}
        favorites = await mass.music.database.get_rows(DB_TABLE_FAVORITES, {"user_id": "user-a"})
        assert [row["item_id"] for row in favorites] == [int(joined.item_id)]
        row = await mass.music.database.get_row(DB_TABLE_TRACKS, {"item_id": int(joined.item_id)})
        assert row is not None
        assert row["play_count"] == 7


@pytest.mark.parametrize("error", [None, ResourceTemporarilyUnavailable("timeout")])
@pytest.mark.parametrize("others", [{}, {2: RECORDING_A}, {3: RECORDING_B}])
async def test_sync_leaves_files_of_two_servers_with_the_same_item_id_together(
    mass: MusicAssistant, others: dict[int, str | None], error: Exception | None
) -> None:
    """A retagged file does not take another server's file with the same item id along."""
    first, second = "plex--first", "plex--second"
    for instance in (first, second):
        mass._providers[instance] = _FilesStub(mass, streaming=False, instance=instance)
    await _sync(mass, {1: RECORDING_A, **others}, instance=first)
    await _sync(mass, {1: RECORDING_A}, instance=second)
    stub = mass.get_provider(second)
    assert isinstance(stub, _FilesStub)

    stub.get_track_error = error
    await _sync(mass, {1: RECORDING_B, **others}, instance=first)
    stub.get_track_error = None
    await _sync(mass, {1: RECORDING_A}, instance=second)

    shared = next(x for x in await _library_tracks(mass) if "file-1" in _file_ids(x))
    assert _recording_ids(shared) == {RECORDING_A}
    assert {x.provider_instance for x in shared.provider_mappings if x.item_id == "file-1"} == {
        first,
        second,
    }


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
