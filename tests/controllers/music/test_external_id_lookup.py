"""Tests for the indexed external id lookup of media items."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ExternalID, ProviderFeature, ProviderType
from music_assistant_models.errors import ProviderUnavailableError
from music_assistant_models.media_items import Album, Artist, ProviderMapping, Track, UniqueList

from music_assistant.constants import DB_TABLE_EXTERNAL_ID_LOOKUP
from music_assistant.controllers.music import MusicController
from music_assistant.mass import MusicAssistant

from .helpers import ISRC, create_track

MBID = "b1a9c0e9-d987-4042-ae91-78d6a3267d69"
ISRC_2 = "GBAYE6300412"
BARCODE = "0724354283857"


@pytest.fixture
async def music(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicController]:
    """Return a music controller with a real library database."""
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    # remove_item_from_library routes audio analysis cleanup through the AA controller
    mass_minimal.streams = MagicMock()
    mass_minimal.streams.audio_analysis.delete_audio_analysis = AsyncMock()
    # a lookup on the providers remembers what it found in the cache
    await mass_minimal.cache._setup_database()
    await controller._setup_database()
    yield controller
    if controller._database:
        await controller._database.close()


async def _get_lookup_rows(music: MusicController, item_id: int | str) -> set[tuple[str, str]]:
    """Return the (external_id_type, external_id) lookup rows stored for a track."""
    return {
        (row["external_id_type"], row["external_id"])
        for row in await music.database.get_rows(
            DB_TABLE_EXTERNAL_ID_LOOKUP, {"media_type": "track", "item_id": int(item_id)}
        )
    }


def _create_album(
    provider_instance: str,
    item_id: str,
    name: str,
    artist_name: str,
    year: int,
    barcode: str = BARCODE,
) -> Album:
    """
    Create an album as received from a music provider.

    :param provider_instance: Provider instance the album originates from.
    :param item_id: Provider-native album identifier.
    :param name: Album name.
    :param artist_name: Album artist name.
    :param year: Album release year.
    :param barcode: Album barcode.
    """
    provider_domain = provider_instance.rsplit("_", 1)[0]
    return Album(
        item_id=item_id,
        provider=provider_instance,
        name=name,
        year=year,
        external_ids={(ExternalID.BARCODE, barcode)},
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=provider_domain,
                provider_instance=provider_instance,
            )
        },
        artists=UniqueList(
            [
                Artist(
                    item_id=f"{item_id}_artist",
                    provider=provider_instance,
                    name=artist_name,
                    provider_mappings={
                        ProviderMapping(
                            item_id=f"{item_id}_artist",
                            provider_domain=provider_domain,
                            provider_instance=provider_instance,
                        )
                    },
                )
            ]
        ),
    )


def _register_provider(music: MusicController, instance_id: str, streaming: bool) -> None:
    """Register a music provider instance: a streaming one, or one for the user's own files."""
    provider = MagicMock()
    provider.type = ProviderType.MUSIC
    provider.available = True
    provider.domain = instance_id.split("_", maxsplit=1)[0]
    provider.instance_id = instance_id
    provider.is_streaming_provider = streaming
    provider.on_item_updated = AsyncMock()
    music.mass._providers[instance_id] = provider


def _track_with_id(
    provider_instance: str,
    item_id: str,
    name: str,
    artist_name: str,
    external_id: tuple[ExternalID, str] = (ExternalID.ISRC, ISRC),
) -> Track:
    """Create a provider track by the given artist that carries one external id."""
    track = create_track(provider_instance, item_id, name=name)
    track.external_ids = {external_id}
    track.artists[0].name = artist_name
    return track


async def _library_artist_names(music: MusicController) -> list[list[str]]:
    """Return the artist names of every library track, ordered by track id."""
    tracks = await music.tracks.get_library_items_by_query(limit=0)
    return [
        [artist.name for artist in track.artists]
        for track in sorted(tracks, key=lambda track: int(track.item_id))
    ]


async def test_same_isrc_from_two_providers_dedupes(music: MusicController) -> None:
    """Two providers exposing the same track with an identical ISRC merge into one item."""
    library_track_1 = await music.tracks.add_item_to_library(create_track("spotify_1", "track_abc"))
    library_track_2 = await music.tracks.add_item_to_library(create_track("tidal_1", "track_xyz"))

    assert library_track_1.item_id == library_track_2.item_id
    assert len(library_track_2.provider_mappings) == 2
    assert await music.database.get_count(music.tracks.db_table) == 1


async def test_formatted_isrc_from_two_providers_dedupes(music: MusicController) -> None:
    """Equivalent formatted ISRC values merge into one library track."""
    first = create_track("spotify_1", "track_abc", isrc="US-RC1-76-07839")
    second = create_track("tidal_1", "track_xyz", isrc="usrc17607839")

    library_track_1 = await music.tracks.add_item_to_library(first)
    library_track_2 = await music.tracks.add_item_to_library(second)

    assert library_track_1.item_id == library_track_2.item_id
    assert library_track_2.external_ids == {(ExternalID.ISRC, ISRC)}
    untyped_match = await music.tracks.get_library_item_by_external_id("US-RC1-76-07839")
    assert untyped_match is not None
    assert untyped_match.item_id == library_track_1.item_id


@pytest.mark.parametrize(
    "external_id",
    [(ExternalID.ISRC, ISRC), (ExternalID.MB_RECORDING, MBID)],
    ids=["isrc", "mb_recording"],
)
async def test_files_sharing_only_an_id_stay_apart(
    music: MusicController, external_id: tuple[ExternalID, str]
) -> None:
    """Two files that share an id in their tags but no title or artist are two tracks."""
    _register_provider(music, "filesystem_1", streaming=False)
    await music.tracks.add_item_to_library(
        _track_with_id("filesystem_1", "slade.mp3", "Merry Xmas Everybody", "Slade", external_id)
    )
    await music.tracks.add_item_to_library(
        _track_with_id(
            "filesystem_1", "mozart.mp3", "Requiem", "Wolfgang Amadeus Mozart", external_id
        )
    )

    assert await _library_artist_names(music) == [["Slade"], ["Wolfgang Amadeus Mozart"]]


@pytest.mark.parametrize(
    ("first_instance", "second_instance"),
    [("filesystem_1", "spotify_1"), ("spotify_1", "filesystem_1")],
    ids=["file first", "file second"],
)
async def test_file_and_streaming_track_sharing_only_an_id_stay_apart(
    music: MusicController, first_instance: str, second_instance: str
) -> None:
    """A file and a streaming track that share only an id are two tracks, in either order."""
    _register_provider(music, "filesystem_1", streaming=False)
    _register_provider(music, "spotify_1", streaming=True)
    await music.tracks.add_item_to_library(
        _track_with_id(first_instance, "slade", "Merry Xmas Everybody", "Slade")
    )
    await music.tracks.add_item_to_library(
        _track_with_id(second_instance, "mozart", "Requiem", "Wolfgang Amadeus Mozart")
    )

    assert await _library_artist_names(music) == [["Slade"], ["Wolfgang Amadeus Mozart"]]


@pytest.mark.parametrize(
    ("library_name", "library_artist", "name", "artist_name"),
    [
        ("So What", "Pink", "So What", "Alecia Moore"),
        ("So What", "Pink", "SO WHAT", "Alecia Moore"),
        ("So What", "Pink", "So What (Radio Edit)", "Alecia Moore"),
        ("Stupid Girls", "Pink", "Stupid Girl", "Alecia Moore"),
        ("Stupid Girls", "Pink", "Stupid Girl (Radio Edit)", "Alecia Moore"),
        ("So What", "Pink", "Another Title", "pink"),
        ("So What", "Pink", "Another Title", "P!nk"),
        ("Yesterday", "The Beatles", "Another Title", "The Beatels"),
    ],
    ids=[
        "same title",
        "title in capitals",
        "title with version",
        "title with typo",
        "title with typo and version",
        "artist in lower case",
        "artist with punctuation",
        "artist with typo",
    ],
)
@pytest.mark.parametrize("second_instance", ["filesystem_1", "spotify_1"])
async def test_tracks_sharing_an_id_and_a_title_or_artist_merge(
    music: MusicController,
    library_name: str,
    library_artist: str,
    name: str,
    artist_name: str,
    second_instance: str,
) -> None:
    """A file's library track takes in a track that shares an id and its title or an artist."""
    _register_provider(music, "filesystem_1", streaming=False)
    _register_provider(music, "spotify_1", streaming=True)
    first = await music.tracks.add_item_to_library(
        _track_with_id("filesystem_1", "first.mp3", library_name, library_artist)
    )
    second = await music.tracks.add_item_to_library(
        _track_with_id(second_instance, "second", name, artist_name)
    )

    assert second.item_id == first.item_id
    assert await music.database.get_count(music.tracks.db_table) == 1


@pytest.mark.parametrize("second_instance", ["filesystem_1", "spotify_1"])
async def test_library_tracks_sharing_only_a_recording_id_stay_apart(
    music: MusicController, second_instance: str
) -> None:
    """A file and another library track that share only a recording id are not merged later."""
    _register_provider(music, "filesystem_1", streaming=False)
    _register_provider(music, "spotify_1", streaming=True)
    recording_id = (ExternalID.MB_RECORDING, MBID)
    await music.tracks.add_item_to_library(
        _track_with_id("filesystem_1", "slade.mp3", "Merry Xmas Everybody", "Slade", recording_id)
    )
    await music.tracks.add_item_to_library(
        _track_with_id(
            second_instance, "mozart", "Requiem", "Wolfgang Amadeus Mozart", recording_id
        )
    )

    for track in await music.tracks.get_library_items_by_query(limit=0):
        assert await music.tracks.merge_recording_duplicates(track) == set()

    assert await _library_artist_names(music) == [["Slade"], ["Wolfgang Amadeus Mozart"]]


@pytest.mark.parametrize(
    ("untagged_name", "expected_tracks"),
    [("Merry Xmas Everybody", 1), ("track01", 2)],
    ids=["same title", "no shared name"],
)
async def test_files_a_lookup_found_to_be_one_recording(
    music: MusicController, untagged_name: str, expected_tracks: int
) -> None:
    """Two files that a lookup identified as one recording merge when their title agrees."""
    _register_provider(music, "filesystem_1", streaming=False)
    await music.tracks.add_item_to_library(
        _track_with_id("filesystem_1", "track01.mp3", untagged_name, "[unknown]")
    )
    await music.tracks.add_item_to_library(
        _track_with_id(
            "filesystem_1", "slade.mp3", "Merry Xmas Everybody", "Slade", (ExternalID.ISRC, ISRC_2)
        )
    )
    assert await music.database.get_count(music.tracks.db_table) == 2

    await music.tracks.set_identifiers("track01.mp3", "filesystem_1", mbid=MBID)
    await music.tracks.set_identifiers("slade.mp3", "filesystem_1", mbid=MBID)

    assert await music.database.get_count(music.tracks.db_table) == expected_tracks


async def test_streaming_tracks_sharing_only_an_id_merge(music: MusicController) -> None:
    """Tracks of streaming providers that share an id merge, whatever their title and artists."""
    _register_provider(music, "spotify_1", streaming=True)
    _register_provider(music, "tidal_1", streaming=True)
    first = await music.tracks.add_item_to_library(
        _track_with_id("spotify_1", "track_abc", "Original Title", "Original Artist")
    )
    second = await music.tracks.add_item_to_library(
        _track_with_id("tidal_1", "track_xyz", "Other Title", "Other Artist")
    )

    assert second.item_id == first.item_id
    assert await music.database.get_count(music.tracks.db_table) == 1


async def test_matching_checks_more_than_fifty_external_id_candidates(
    music: MusicController,
) -> None:
    """Internal matching paginates every row sharing a non-unique identifier."""
    for index in range(50):
        await music.tracks.add_item_to_library(
            create_track(
                f"provider{index}_1",
                f"collision_{index}",
                name=f"Collision {index}",
                duration=100 + index * 20,
            )
        )
    expected = await music.tracks.add_item_to_library(
        create_track("expected_1", "expected", name="Expected", duration=2000)
    )

    matched = await music.tracks.add_item_to_library(
        create_track("incoming_1", "incoming", name="Different name", duration=2000)
    )

    assert matched.item_id == expected.item_id
    assert await music.database.get_count(music.tracks.db_table) == 51


async def test_non_unique_external_id_candidates_are_all_verified(
    music: MusicController,
) -> None:
    """An unrelated barcode collision does not hide the correct album candidate."""
    unrelated = await music.albums.add_item_to_library(
        _create_album("apple_music_1", "unrelated", "Keeping It All Low", "XP", 2019)
    )
    expected = await music.albums.add_item_to_library(
        _create_album(
            "apple_music_1",
            "expected",
            "#1",
            "Fischerspooner",
            2001,
            barcode="000724354283857",
        )
    )
    await music.database.execute_write(
        f"UPDATE {DB_TABLE_EXTERNAL_ID_LOOKUP} SET external_id = :external_id "
        "WHERE media_type = 'album' AND item_id = :item_id",
        {"external_id": "000724354283857", "item_id": int(expected.item_id)},
    )

    matched = await music.albums.add_item_to_library(
        _create_album("qobuz_1", "qobuz_release", "#1", "Fischerspooner", 2002)
    )

    assert matched.item_id == expected.item_id
    assert matched.item_id != unrelated.item_id
    assert await music.database.get_count(music.albums.db_table) == 2
    assert {mapping.provider_instance for mapping in matched.provider_mappings} == {
        "apple_music_1",
        "qobuz_1",
    }


async def test_get_library_item_by_external_id(music: MusicController) -> None:
    """Library items resolve by external id, both typed and untyped."""
    track = create_track("spotify_1", "track_abc")
    track.external_ids.add((ExternalID.MB_RECORDING, MBID))
    library_track = await music.tracks.add_item_to_library(track)

    # typed lookup
    match = await music.tracks.get_library_item_by_external_id(ISRC, ExternalID.ISRC)
    assert match is not None
    assert match.item_id == library_track.item_id
    match = await music.tracks.get_library_item_by_external_id(MBID, ExternalID.MB_RECORDING)
    assert match is not None
    assert match.item_id == library_track.item_id
    # untyped lookup
    match = await music.tracks.get_library_item_by_external_id(ISRC)
    assert match is not None
    assert match.item_id == library_track.item_id
    # matching is case-insensitive (as the previous LIKE based scan was)
    match = await music.tracks.get_library_item_by_external_id(ISRC.lower(), ExternalID.ISRC)
    assert match is not None
    assert match.item_id == library_track.item_id
    # no (partial) match on wrong type or unknown id
    assert await music.tracks.get_library_item_by_external_id(ISRC, ExternalID.BARCODE) is None
    assert await music.tracks.get_library_item_by_external_id("something-else") is None
    assert await music.tracks.get_library_item_by_external_id(ISRC[:-1]) is None


async def test_get_item_by_external_id_provider_fallback_logs_instance(
    music: MusicController, caplog: pytest.LogCaptureFixture
) -> None:
    """Provider fallback resolves a remote match and logs the failed instance ID for diagnostics."""
    unavailable = MagicMock()
    unavailable.type = ProviderType.MUSIC
    unavailable.available = True
    unavailable.domain = "spotify"
    unavailable.instance_id = "spotify_1"
    unavailable.supported_features = {ProviderFeature.TRACK_BY_EXTERNAL_ID}
    unavailable.get_track_by_external_id = AsyncMock(
        side_effect=ProviderUnavailableError("offline")
    )

    remote = MagicMock()
    remote.type = ProviderType.MUSIC
    remote.available = True
    remote.domain = "spotify"
    remote.instance_id = "spotify_2"
    remote.supported_features = {ProviderFeature.TRACK_BY_EXTERNAL_ID}
    remote_track = create_track("spotify_2", "track_remote")
    remote.get_track_by_external_id = AsyncMock(return_value=remote_track)

    music.mass._providers = {"spotify_1": unavailable, "spotify_2": remote}

    result = await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC)

    assert result is not None
    assert result.item_id == remote_track.item_id
    assert "spotify_1" in caplog.text
    unavailable.get_track_by_external_id.assert_awaited_once()
    remote.get_track_by_external_id.assert_awaited_once()


async def test_external_id_lookup_rows_follow_item_updates(music: MusicController) -> None:
    """The lookup rows are kept in sync when an item is updated or removed."""
    library_track = await music.tracks.add_item_to_library(create_track("spotify_1", "track_abc"))
    assert await _get_lookup_rows(music, library_track.item_id) == {(str(ExternalID.ISRC), ISRC)}

    # an update merges in newly discovered external ids
    update = create_track("spotify_1", "track_abc")
    update.external_ids.add((ExternalID.MB_RECORDING, MBID))
    updated = await music.tracks.update_item_in_library(library_track.item_id, update)
    # the item's external_ids attribute is reconstructed from the lookup table on read
    assert updated.external_ids == {(ExternalID.ISRC, ISRC), (ExternalID.MB_RECORDING, MBID)}
    assert await _get_lookup_rows(music, library_track.item_id) == {
        (str(ExternalID.ISRC), ISRC),
        (str(ExternalID.MB_RECORDING), MBID),
    }

    # an overwrite update replaces the lookup rows
    await music.tracks.update_item_in_library(
        library_track.item_id,
        create_track("spotify_1", "track_abc", isrc="GBUM71029604"),
        overwrite=True,
    )
    assert await _get_lookup_rows(music, library_track.item_id) == {
        (str(ExternalID.ISRC), "GBUM71029604")
    }
    assert await music.tracks.get_library_item_by_external_id(ISRC) is None

    # removal cleans up the lookup rows
    await music.tracks.remove_item_from_library(library_track.item_id)
    assert await _get_lookup_rows(music, library_track.item_id) == set()
