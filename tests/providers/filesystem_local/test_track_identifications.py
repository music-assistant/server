"""Tests for the recordings Local files tracks were identified as by their sound."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import ExternalID

from music_assistant.models.audio_analysis import IdentifiedArtist, TrackIdentification
from music_assistant.providers.filesystem_local.cue import make_cue_track_id
from music_assistant.providers.filesystem_local.identifications import TrackIdentifications
from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    INSTANCE_ID,
    PARSE_TAGS_TARGET,
    Library,
    _load_provider,
    _sync,
)

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.media_items import Track

    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.filesystem_local import LocalFileSystemProvider

RECORDING_MBID = "11111111-1111-1111-1111-111111111111"
ARTIST_MBID = "22222222-2222-2222-2222-222222222222"
IDENTIFICATION = TrackIdentification(
    mbid=RECORDING_MBID,
    title="Bohemian Rhapsody",
    artists=(IdentifiedArtist(name="Queen", mbid=ARTIST_MBID),),
    acoustid="acoustid-1",
    isrcs=("GBUM71029604",),
)
# the length the dummy audio files have
FILE_LENGTH = 180.0


@pytest.fixture(name="library")
def library_fixture(tmp_path: Path) -> Library:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return Library(tmp_path)


async def _track(mass: MusicAssistant, path: str) -> Track:
    """
    Return the library track of a file.

    :param mass: The server that holds the library.
    :param path: The path of the file in the folder of the source.
    """
    track = await mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID)
    assert track is not None
    return track


async def _identify(provider: LocalFileSystemProvider, library: Library, path: str) -> None:
    """
    Tell the source that a file was identified, as an audio analysis provider does.

    :param provider: The source of the file.
    :param library: The folder of the source.
    :param path: The path of the file in the folder of the source.
    """
    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=library.parse)):
        await provider.on_track_identified(path, IDENTIFICATION)


async def test_a_file_without_tags_takes_its_identification_in_the_next_sync(
    mass: MusicAssistant, library: Library
) -> None:
    """A file named by its file name only gets the title, artist and ids it was identified as."""
    library.add("Downloads/track_0042.mp3", title="")
    library.add("Downloads/Waterloo.mp3", artist="ABBA")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    track = await _track(mass, "Downloads/track_0042.mp3")
    assert (track.name, [artist.name for artist in track.artists]) == ("track 0042", ["[unknown]"])

    await _identify(provider, library, "Downloads/track_0042.mp3")

    # only the identified file is read again, once
    assert await _sync(provider, library) == ["track_0042.mp3"]
    track = await _track(mass, "Downloads/track_0042.mp3")
    assert track.name == "Bohemian Rhapsody"
    assert [(artist.name, artist.mbid) for artist in track.artists] == [("Queen", ARTIST_MBID)]
    assert track.mbid == RECORDING_MBID
    assert track.get_external_id(ExternalID.ACOUSTID) == "acoustid-1"
    assert track.get_external_id(ExternalID.ISRC) == "GBUM71029604"
    assert await _sync(provider, library) == []


async def test_a_file_with_an_artist_keeps_the_identification_for_its_next_read(
    mass: MusicAssistant, library: Library
) -> None:
    """A file with an artist is not read again for it, but takes it when it is read again."""
    library.add("Queen/Bohemian Rhapsody (Live).mp3", title="", artist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    await _identify(provider, library, "Queen/Bohemian Rhapsody (Live).mp3")

    assert await _sync(provider, library) == []
    library.change("Queen/Bohemian Rhapsody (Live).mp3", title="", artist="Queen")
    assert await _sync(provider, library) == ["Bohemian Rhapsody (Live).mp3"]
    track = await _track(mass, "Queen/Bohemian Rhapsody (Live).mp3")
    # the version the file name gives stays
    assert (track.name, track.version) == ("Bohemian Rhapsody", "Live")
    assert [artist.name for artist in track.artists] == ["Queen"]
    assert track.mbid == RECORDING_MBID


async def test_the_tags_win_over_the_identification(mass: MusicAssistant, library: Library) -> None:
    """The title and recording id of the tags stay, the identification only fills gaps."""
    tagged_mbid = "33333333-3333-3333-3333-333333333333"
    library.add(
        "Queen/Bohemian Rhapsody.mp3",
        title="Bohemian Rhapsody (Remastered 2011)",
        musicbrainzrecordingid=tagged_mbid,
    )
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    await _identify(provider, library, "Queen/Bohemian Rhapsody.mp3")

    assert await _sync(provider, library) == ["Bohemian Rhapsody.mp3"]
    track = await _track(mass, "Queen/Bohemian Rhapsody.mp3")
    assert (track.name, track.version) == ("Bohemian Rhapsody", "Remastered 2011")
    assert [artist.name for artist in track.artists] == ["Queen"]
    assert track.mbid == tagged_mbid
    assert track.get_external_id(ExternalID.ACOUSTID) == "acoustid-1"
    # the ISRC is that of the identified recording, which is not the one the tags name
    assert track.get_external_id(ExternalID.ISRC) is None


async def test_a_title_tag_that_names_another_song_ignores_the_identification(
    mass: MusicAssistant, library: Library
) -> None:
    """A file whose title tag contradicts the identified title takes nothing from it."""
    library.add("Unsorted/intro.mp3", title="Intro")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    await _identify(provider, library, "Unsorted/intro.mp3")

    assert await _sync(provider, library) == ["intro.mp3"]
    track = await _track(mass, "Unsorted/intro.mp3")
    assert (track.name, [artist.name for artist in track.artists]) == ("Intro", ["[unknown]"])
    assert track.mbid is None
    assert track.get_external_id(ExternalID.ACOUSTID) is None
    # nothing loops: the file is not read again
    assert await _sync(provider, library) == []


async def test_the_files_to_read_again_survive_a_restart(
    mass: MusicAssistant, library: Library
) -> None:
    """The files the next sync reads again are stored, not held in memory."""
    library.add("Downloads/track_0042.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)

    await _identify(provider, library, "Downloads/track_0042.mp3")

    restarted = TrackIdentifications(provider)
    assert await restarted.files_to_read_again() == {"Downloads/track_0042.mp3"}
    assert await restarted.get("Downloads/track_0042.mp3", FILE_LENGTH) == IDENTIFICATION


async def test_the_identification_of_a_removed_file_is_dropped(
    mass: MusicAssistant, library: Library
) -> None:
    """A sync that finds a file removed forgets its identification."""
    library.add("Downloads/track_0042.mp3", title="")
    library.add("Downloads/Waterloo.mp3", artist="ABBA")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    await _identify(provider, library, "Downloads/track_0042.mp3")
    await _sync(provider, library)

    library.remove("Downloads/track_0042.mp3")
    await _sync(provider, library)

    assert await TrackIdentifications(provider).get("Downloads/track_0042.mp3", FILE_LENGTH) is None


async def test_another_file_under_the_same_name_does_not_take_the_identification(
    mass: MusicAssistant, library: Library
) -> None:
    """A file that replaces an identified one is not named after it, and the name is dropped."""
    library.add("Downloads/track_0042.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    await _identify(provider, library, "Downloads/track_0042.mp3")
    await _sync(provider, library)
    assert (await _track(mass, "Downloads/track_0042.mp3")).name == "Bohemian Rhapsody"

    library.replace("Downloads/track_0042.mp3", duration=FILE_LENGTH + 65, title="")
    assert await _sync(provider, library) == ["track_0042.mp3"]

    track = await _track(mass, "Downloads/track_0042.mp3")
    assert (track.name, [artist.name for artist in track.artists]) == ("track 0042", ["[unknown]"])
    identifications = TrackIdentifications(provider)
    assert await identifications.get("Downloads/track_0042.mp3", FILE_LENGTH) is None


async def test_a_file_whose_tags_changed_keeps_its_name(
    mass: MusicAssistant, library: Library
) -> None:
    """A change of the tags of an identified file leaves its identification in place."""
    library.add("Downloads/track_0042.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    await _identify(provider, library, "Downloads/track_0042.mp3")
    await _sync(provider, library)

    library.change("Downloads/track_0042.mp3", title="", genre="Rock")
    assert await _sync(provider, library) == ["track_0042.mp3"]

    track = await _track(mass, "Downloads/track_0042.mp3")
    assert (track.name, [artist.name for artist in track.artists]) == (
        "Bohemian Rhapsody",
        ["Queen"],
    )
    assert track.mbid == RECORDING_MBID


async def test_a_file_that_is_gone_keeps_no_identification(
    mass: MusicAssistant, library: Library
) -> None:
    """An identification that arrives for a file that was removed meanwhile is not kept."""
    library.add("Downloads/track_0042.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    (library.root / "Downloads/track_0042.mp3").unlink()

    await _identify(provider, library, "Downloads/track_0042.mp3")

    identifications = TrackIdentifications(provider)
    assert await identifications.get("Downloads/track_0042.mp3", FILE_LENGTH) is None
    assert await identifications.files_to_read_again() == frozenset()


async def test_cue_tracks_and_other_content_are_not_kept(
    mass: MusicAssistant, library: Library
) -> None:
    """A track of a CUE sheet is named by its sheet, and only a music source keeps any."""
    library.add("Downloads/track_0042.mp3", title="")
    provider = await _load_provider(mass, library)
    identifications = TrackIdentifications(provider)
    cue_track_id = make_cue_track_id("Live/concert.cue", 3)

    await _identify(provider, library, cue_track_id)
    provider.media_content_type = "audiobooks"
    await _identify(provider, library, "Downloads/track_0042.mp3")

    assert await identifications.get(cue_track_id, FILE_LENGTH) is None
    assert await identifications.get("Downloads/track_0042.mp3", FILE_LENGTH) is None


async def test_removing_the_source_forgets_its_identifications(
    mass: MusicAssistant, library: Library
) -> None:
    """The identifications are kept through a cache clear, so removing the source drops them."""
    library.add("Downloads/track_0042.mp3", title="")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    await _identify(provider, library, "Downloads/track_0042.mp3")
    identifications = TrackIdentifications(provider)

    await mass.cache.clear()
    assert await identifications.get("Downloads/track_0042.mp3", FILE_LENGTH) == IDENTIFICATION

    await provider.unload(is_removed=True)
    assert await identifications.get("Downloads/track_0042.mp3", FILE_LENGTH) is None
    assert await identifications.files_to_read_again() == frozenset()
