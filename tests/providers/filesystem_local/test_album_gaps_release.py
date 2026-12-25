"""Tests for an album with gaps in its tags completed from the MusicBrainz release it is."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import ExternalID, MediaType
from music_assistant_models.errors import RetriesExhausted

from music_assistant.providers.filesystem_local.constants import (
    CACHE_CATEGORY_ALBUM_RELEASES,
    CONF_REREAD_ALL_FILES_DUE,
)
from music_assistant.providers.filesystem_local.missing_tags import (
    AlbumTracks,
    TrackSummary,
    album_question,
)
from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    INSTANCE_ID,
    PARSE_TAGS_TARGET,
    Library,
    _albums,
    _load_provider,
    _sync,
)
from tests.providers.filesystem_local.test_folder_release import (
    JAZZ_TITLES,
    NEWS_TITLES,
    QUEEN_MBID,
    _mbid,
    _musicbrainz_knows,
    _release,
    _track,
    _track_album_id,
    _without_musicbrainz,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.musicbrainz.models import MusicBrainzRelease

DUET_TITLES = ("Regiment", "Help Me Somebody", "The Jezebel Spirit")
ENO_MBID = _mbid("artist-Brian Eno")
BYRNE_MBID = _mbid("artist-David Byrne")


@pytest.fixture(name="library")
def library_fixture(tmp_path: Path) -> Library:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return Library(tmp_path)


async def _album_artists(mass: MusicAssistant) -> dict[str, list[str]]:
    """
    Return the names of the album artists of each album in the library, by album name.

    :param mass: The server that holds the library.
    """
    return {
        album.name: sorted(artist.name for artist in album.artists)
        for album in await mass.music.albums.library_items()
    }


def _add_duets(library: Library, folder: str = "Bush of Ghosts") -> None:
    """
    Add the files of an album by two artists, each file tagged with one of them.

    :param library: The folder of the source.
    :param folder: The folder to add the files to.
    """
    for number, (title, artist) in enumerate(
        zip(DUET_TITLES, ("Brian Eno", "David Byrne", "Brian Eno"), strict=True), start=1
    ):
        library.add(
            f"{folder}/{title}.mp3",
            title=title,
            artist=artist,
            album="My Life in the Bush of Ghosts",
            track=str(number),
        )


def _duets_release() -> MusicBrainzRelease:
    """Return the release of the album by two artists."""
    return _release(
        DUET_TITLES,
        title="My Life in the Bush of Ghosts",
        artists=(("Brian Eno", ENO_MBID), ("David Byrne", BYRNE_MBID)),
    )


def _add_jazz(library: Library, folder: str = "Queen/Jazz", **tags: str) -> None:
    """
    Add the files of Jazz with album, title and artist tags, but without track numbers.

    :param library: The folder of the source.
    :param folder: The folder to add the files to.
    :param tags: Tags every file gets as well.
    """
    for title in JAZZ_TITLES:
        library.add(f"{folder}/{title}.mp3", title=title, artist="Queen", album="Jazz", **tags)


def _summary(artist: str, has_album_artist: bool = False) -> TrackSummary:
    """
    Return the summary of a file of the album Hits.

    :param artist: The main artist of the file.
    :param has_album_artist: Whether the file has an album artist tag.
    """
    return TrackSummary(
        album="Hits",
        main_artist=artist,
        disc=None,
        track=1,
        compilation=False,
        has_album_artist=has_album_artist,
        title="Track",
        folder="Hits",
    )


@pytest.mark.parametrize(
    ("folder", "artists", "tag_gaps", "asked"),
    [
        ("Hits", ("ABBA", "Blondie"), (), ("Hits", None)),
        ("Hits", ("ABBA", "ABBA"), (0,), ("Hits", "ABBA")),
        ("Hits", ("ABBA", "ABBA"), (), None),
        ("Hits", ("ABBA & Blondie", "ABBA & Blondie"), (), None),
        ("Hits", ("ABBA", ("Blondie", True)), (), None),
        ("Hits", ("ABBA",), (0,), None),
        ("CD1", ("ABBA", "Blondie"), (0,), None),
        ("Hits (Disc 2)", ("ABBA", "Blondie"), (0,), None),
        ("Hits Vol. 2", ("ABBA", "Blondie"), (), ("Hits", None)),
        ("", ("ABBA", "Blondie"), (0,), None),
    ],
    ids=[
        "different artists",
        "a file with a gap",
        "one artist",
        "an artist tag that names two artists",
        "an album artist tag",
        "one file",
        "disc folder under the root",
        "a disc in the folder name",
        "a volume in the folder name",
        "root",
    ],
)
def test_the_albums_that_are_asked_about(
    folder: str,
    artists: tuple[str | tuple[str, bool], ...],
    tag_gaps: tuple[int, ...],
    asked: tuple[str, str | None] | None,
) -> None:
    """An album of several files is asked about for a gap in its tags, by the artist they share."""
    paths = [f"{folder}/{number}.mp3" for number in range(len(artists))]
    album_tracks = {
        path: _summary(*((artist,) if isinstance(artist, str) else artist))
        for path, artist in zip(paths, artists, strict=True)
    }

    question = album_question(folder, album_tracks, {paths[index] for index in tag_gaps})

    assert (question and (question.album, question.artist)) == asked


async def test_an_album_of_several_artists_gets_the_artists_of_its_release(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Without album artist tags, the release gives the album artists instead of Various Artists."""
    release_by_tracks.side_effect = _musicbrainz_knows(_duets_release())
    _add_duets(library)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _album_artists(mass) == {
        "My Life in the Bush of Ghosts": ["Brian Eno", "David Byrne"]
    }
    album = await mass.music.albums.get_library_item(
        await _track_album_id(mass, "Bush of Ghosts/Regiment.mp3")
    )
    assert len(await mass.music.albums.get_library_album_tracks(album.item_id)) == 3
    artists = [await mass.music.artists.get_library_item(item.item_id) for item in album.artists]
    assert {artist.mbid for artist in artists} == {ENO_MBID, BYRNE_MBID}
    # searched by the album tag, without an artist as the files name two
    release_by_tracks.assert_awaited_once()
    assert release_by_tracks.await_args_list[0].args[:2] == ("My Life in the Bush of Ghosts", None)


async def test_an_album_nfo_beats_the_album_artists_of_the_release(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """The album artist an album.nfo names stays, while the release fills the rest."""
    release_by_tracks.side_effect = _musicbrainz_knows(_duets_release())
    _add_duets(library)
    (library.root / "Bush of Ghosts" / "album.nfo").write_bytes(
        b"<album><title>My Life in the Bush of Ghosts</title>"
        b"<albumartist>Brian Eno</albumartist></album>"
    )
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _album_artists(mass) == {"My Life in the Bush of Ghosts": ["Brian Eno"]}
    assert (await _track(mass, "Bush of Ghosts/Regiment.mp3"))["mbid"] == _mbid(
        "recording-Regiment"
    )
    release_by_tracks.assert_awaited_once()


async def test_an_album_in_a_folder_named_after_a_volume_gets_its_release(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A volume in the folder name belongs to the album name, so the folder is no disc folder."""
    release_by_tracks.side_effect = _musicbrainz_knows(_duets_release())
    _add_duets(library, folder="Bush of Ghosts Vol. 2")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _album_artists(mass) == {
        "My Life in the Bush of Ghosts": ["Brian Eno", "David Byrne"]
    }


async def test_an_album_without_track_numbers_gets_them_with_its_ids(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """The release fills titles, numbers and ids; the album and album artist tags stay."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    tags = {"artist": "Queen", "album": "jazz", "albumartist": "Queen + Friends"}
    library.add("Queen/Jazz/mustapha.mp3", title="", **tags)
    library.add("Queen/Jazz/Fat Bottomed Girls.mp3", title="Fat Bottomed Girls", **tags)
    # no album tag: it takes the album of its folder, so it is a track of the album too
    library.add("Queen/Jazz/Jealousy.mp3", title="Jealousy", artist="Queen")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"jazz / Queen + Friends": sorted(JAZZ_TITLES)}
    assert await _track(mass, "Queen/Jazz/mustapha.mp3") == {
        "album": "jazz",
        "disc": 1,
        "track": 1,
        "mbid": _mbid("recording-Mustapha"),
        "artists": ["Queen"],
    }
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["track"] == 3
    album = await mass.music.albums.get_library_item(
        await _track_album_id(mass, "Queen/Jazz/mustapha.mp3")
    )
    assert album.get_external_id(ExternalID.MB_RELEASEGROUP) == _mbid("group-Jazz")
    release_by_tracks.assert_awaited_once()
    album_name, artist, tracks = release_by_tracks.await_args_list[0].args
    assert (album_name, artist, len(tracks)) == ("jazz", "Queen", 3)


async def test_a_complete_album_is_not_asked_nor_its_folder_read(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """An album whose files have all their tags costs nothing more, also when a file changes."""
    for number, title in enumerate(JAZZ_TITLES, start=1):
        library.add(
            f"Queen/Jazz/{title}.mp3",
            title=title,
            artist="Queen",
            album="Jazz",
            albumartist="Queen",
            track=str(number),
        )
    provider = await _load_provider(mass, library)

    with patch.object(AlbumTracks, "_read_folder") as read_folder:
        await _sync(provider, library)
        library.change(
            "Queen/Jazz/Jealousy.mp3",
            title="Jealousy",
            artist="Queen",
            album="Jazz",
            albumartist="Queen",
            track="3",
            genre="Rock",
        )
        assert await _sync(provider, library) == ["Jealousy.mp3"]

    read_folder.assert_not_called()
    release_by_tracks.assert_not_awaited()


async def test_each_album_of_a_folder_is_asked_on_its_own(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Two albums in one folder are two questions, each with the files that name it."""
    release_by_tracks.side_effect = _musicbrainz_knows(
        _release(), _release(NEWS_TITLES, title="News of the World")
    )
    _add_jazz(library, "Queen/Best of")
    for title in NEWS_TITLES:
        library.add(
            f"Queen/Best of/{title}.mp3", title=title, artist="Queen", album="News of the World"
        )
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {
        "Jazz / Queen": sorted(JAZZ_TITLES),
        "News of the World / Queen": sorted(NEWS_TITLES),
    }
    assert (await _track(mass, "Queen/Best of/We Are the Champions.mp3"))["track"] == 2
    assert sorted(
        (call.args[0], len(call.args[2])) for call in release_by_tracks.await_args_list
    ) == [("Jazz", 3), ("News of the World", 2)]


async def test_an_album_in_a_disc_folder_is_asked_as_its_album_folder(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A disc folder is asked with its album folder; one directly under the root is no question."""
    release_by_tracks.side_effect = _musicbrainz_knows(
        _release(), _release(NEWS_TITLES, title="News of the World")
    )
    _add_jazz(library, "Queen/Jazz/CD1")
    for title in NEWS_TITLES:
        library.add(f"CD1/{title}.mp3", title=title, artist="Queen", album="News of the World")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    release_by_tracks.assert_awaited_once()
    assert release_by_tracks.await_args_list[0].args[0] == "Jazz"
    assert (await _track(mass, "Queen/Jazz/CD1/Mustapha.mp3"))["track"] == 1
    assert (await _track(mass, "Queen/Jazz/CD1/Mustapha.mp3"))["disc"] == 1
    assert (await _track(mass, "CD1/We Will Rock You.mp3"))["track"] == 0
    stored = await provider.cache.get(
        '["Queen/Jazz","jazz"]',
        provider=INSTANCE_ID,
        category=CACHE_CATEGORY_ALBUM_RELEASES,
    )
    assert sorted(stored["release"]["files"]) == sorted(f"CD1/{title}.mp3" for title in JAZZ_TITLES)


async def test_an_album_of_several_artists_in_disc_folders_gets_the_artists_of_its_release(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """The disc folders of an album without album artist tags are asked as one album."""
    discs = (DUET_TITLES[:2], (DUET_TITLES[2], "Qu'ran"))
    release_by_tracks.side_effect = _musicbrainz_knows(
        _release(
            *discs,
            title="My Life in the Bush of Ghosts",
            artists=(("Brian Eno", ENO_MBID), ("David Byrne", BYRNE_MBID)),
        )
    )
    for disc, titles in enumerate(discs, start=1):
        for number, (title, artist) in enumerate(
            zip(titles, ("Brian Eno", "David Byrne"), strict=True), start=1
        ):
            library.add(
                f"Bush of Ghosts/CD{disc}/{title}.mp3",
                title=title,
                artist=artist,
                album="My Life in the Bush of Ghosts",
                track=str(number),
            )
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _album_artists(mass) == {
        "My Life in the Bush of Ghosts": ["Brian Eno", "David Byrne"]
    }
    assert (await _track(mass, "Bush of Ghosts/CD2/Qu'ran.mp3"))["disc"] == 2
    release_by_tracks.assert_awaited_once()
    album, artist, tracks = release_by_tracks.await_args_list[0].args
    assert (album, artist) == ("My Life in the Bush of Ghosts", None)
    assert [track.disc_number for track in tracks] == [1, 1, 2, 2]


async def test_no_release_is_asked_again_only_when_all_files_are_read_again(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """An album MusicBrainz has no release for is not asked again when a file changes."""
    # with album artist tags, so a change reads no other file of the album again
    _add_jazz(library, albumartist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    # a change outside the question keeps its outcome
    library.change(
        "Queen/Jazz/Mustapha.mp3",
        title="Mustapha",
        artist="Queen",
        album="Jazz",
        albumartist="Queen",
        genre="Rock",
    )

    assert await _sync(provider, library) == ["Mustapha.mp3"]
    release_by_tracks.assert_awaited_once()
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["track"] == 0

    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)
    await _sync(provider, library)

    assert release_by_tracks.await_count == 2
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["track"] == 1


async def test_musicbrainz_that_cannot_be_asked_is_asked_at_the_next_sync(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """An album keeps what it had while MusicBrainz is down, and is asked at the next sync."""
    release_by_tracks.side_effect = RetriesExhausted("offline")
    _add_duets(library)
    _add_jazz(library)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _album_artists(mass) == {
        "Jazz": ["Queen"],
        "My Life in the Bush of Ghosts": ["Various Artists"],
    }
    # asking stops for the rest of the sync
    release_by_tracks.assert_awaited_once()

    release_by_tracks.reset_mock(side_effect=True)
    release_by_tracks.side_effect = _musicbrainz_knows(_release(), _duets_release())

    # without any file change, both albums are asked and their files read again
    assert len(await _sync(provider, library)) == len(JAZZ_TITLES) + len(DUET_TITLES)
    assert await _album_artists(mass) == {
        "Jazz": ["Queen"],
        "My Life in the Bush of Ghosts": ["Brian Eno", "David Byrne"],
    }
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["track"] == 3
    assert release_by_tracks.await_count == 2
    assert await _sync(provider, library) == []


async def test_an_album_that_could_not_be_asked_is_asked_after_a_restart(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """An album MusicBrainz failed to answer for stays to ask, however long that takes."""
    release_by_tracks.side_effect = RetriesExhausted("offline")
    # with album artist tags, so nothing but the stored question brings the album up again
    _add_jazz(library, albumartist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    release_by_tracks.assert_awaited_once()

    # a restart drops all the source kept in memory, and MusicBrainz is still down
    provider._album_tracks = AlbumTracks(provider)
    assert await _sync(provider, library) == []
    assert release_by_tracks.await_count == 2
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["track"] == 0

    provider._album_tracks = AlbumTracks(provider)
    release_by_tracks.side_effect = _musicbrainz_knows(_release())

    assert len(await _sync(provider, library)) == len(JAZZ_TITLES)
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["track"] == 1
    assert release_by_tracks.await_count == 3
    # answered, so nothing is left to ask
    assert await _sync(provider, library) == []
    assert release_by_tracks.await_count == 3


async def test_a_matched_album_follows_the_files_it_has(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A file that comes to or goes from a matched album asks again for the files it has now."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    _add_jazz(library, albumartist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["track"] == 3

    # one file too many: no release, so the other files lose what it gave them
    library.add(
        "Queen/Jazz/Outtake.mp3", title="Outtake", artist="Queen", album="Jazz", albumartist="Queen"
    )
    assert len(await _sync(provider, library)) == len(JAZZ_TITLES) + 1
    assert release_by_tracks.await_count == 2
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["track"] == 0

    # the file moves to another album: the release again
    library.change(
        "Queen/Jazz/Outtake.mp3",
        title="Outtake",
        artist="Queen",
        album="B-sides",
        albumartist="Queen",
    )
    assert len(await _sync(provider, library)) == len(JAZZ_TITLES) + 1
    assert release_by_tracks.await_count == 3
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["track"] == 3

    library.remove("Queen/Jazz/Mustapha.mp3")
    assert len(await _sync(provider, library)) == len(JAZZ_TITLES) - 1
    assert release_by_tracks.await_count == 4
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["track"] == 0


async def test_loose_files_with_gaps_ask_and_store_nothing(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A folder of loose files, each of its own album, is no question and leaves no outcome."""
    for title in ("Waterloo", "Heart of Glass", "Jealousy"):
        # without a track number
        library.add(f"Singles/{title}.mp3", title=title, artist="Queen", album=title)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    release_by_tracks.assert_not_awaited()
    assert (
        await mass.cache.get_all(provider=INSTANCE_ID, category=CACHE_CATEGORY_ALBUM_RELEASES) == {}
    )


async def test_an_album_is_looked_up_once_for_all_its_files(
    mass: MusicAssistant, library: Library
) -> None:
    """A sync reads the stored outcome of an album once, however many of its files it reads."""
    for number, title in enumerate(JAZZ_TITLES, start=1):
        library.add(
            f"Queen/Jazz/{title}.mp3",
            title=title,
            artist="Queen",
            album="Jazz",
            albumartist="Queen",
            track=str(number),
        )
    provider = await _load_provider(mass, library)

    with patch.object(mass.cache, "get", wraps=mass.cache.get) as cache_get:
        await _sync(provider, library)

    assert [
        call.args[0]
        for call in cache_get.call_args_list
        if call.kwargs.get("category") == CACHE_CATEGORY_ALBUM_RELEASES
    ] == ['["Queen/Jazz","jazz"]']


async def test_an_existing_library_gets_the_album_artists_of_its_compilations(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A Various Artists album is asked at the next sync, unless its tags make it one."""
    _add_duets(library)
    for number, (title, artist) in enumerate(
        (("Waterloo", "ABBA"), ("Heart of Glass", "Blondie")), 1
    ):
        library.add(
            f"Hits/{title}.mp3",
            title=title,
            artist=artist,
            album="Hits",
            albumartist="Various Artists",
            track=str(number),
        )
    provider = await _load_provider(mass, library)
    with _without_musicbrainz(mass):
        await _sync(provider, library)
    assert await _album_artists(mass) == {
        "Hits": ["Various Artists"],
        "My Life in the Bush of Ghosts": ["Various Artists"],
    }
    release_by_tracks.side_effect = _musicbrainz_knows(_duets_release())

    # only the files of the album without album artist tags: the other folder was never read
    assert await _sync(provider, library) == sorted(f"{title}.mp3" for title in DUET_TITLES)

    assert await _album_artists(mass) == {
        "Hits": ["Various Artists"],
        "My Life in the Bush of Ghosts": ["Brian Eno", "David Byrne"],
    }
    release_by_tracks.assert_awaited_once()

    # the outcome is kept: nothing is asked, read or looked at again
    with patch.object(AlbumTracks, "_read_folder") as read_folder:
        assert await _sync(provider, library) == []
    read_folder.assert_not_called()
    release_by_tracks.assert_awaited_once()


async def test_files_with_all_their_tags_follow_the_release_of_their_album(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Files read before a file with a gap gave their album a release are read again for it."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    complete = {"Queen/Jazz/Fat Bottomed Girls.mp3": "2", "Queen/Jazz/Jealousy.mp3": "3"}
    for path, number in complete.items():
        library.add(path, artist="Queen", album="Jazz", albumartist="Queen", track=number)
    # without a track number: the only file of the album that asks
    library.add("Queen/Jazz/Mustapha.mp3", artist="Queen", album="Jazz", albumartist="Queen")
    provider = await _load_provider(mass, library)
    album_tracks = provider._album_tracks
    processed = album_tracks.processed
    complete_processed = asyncio.Event()

    def _processed(path: str) -> None:
        processed(path)
        if complete.keys() <= album_tracks._passed_over and path in complete:
            complete_processed.set()

    async def _parse_after_complete_files(path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("Mustapha.mp3"):
            await asyncio.wait_for(complete_processed.wait(), 10)
        return await library.parse(path, *args, **kwargs)

    with (
        patch.object(album_tracks, "processed", side_effect=_processed),
        patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=_parse_after_complete_files)) as parse,
    ):
        await provider.sync_library(MediaType.TRACK)

    # the files with all their tags are read again in the same first sync, the other is not
    read = [Path(call.args[0]).name for call in parse.await_args_list]
    assert read.count("Mustapha.mp3") == 1
    for title in JAZZ_TITLES:
        assert (await _track(mass, f"Queen/Jazz/{title}.mp3"))["mbid"] == _mbid(
            f"recording-{title}"
        )
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["track"] == 1
    release_by_tracks.assert_awaited_once()


async def test_outside_a_sync_only_a_stored_outcome_counts(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Reading a file outside a sync never asks MusicBrainz, but uses what a sync found."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    _add_jazz(library)
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    # an album a sync could not ask for yet
    _add_jazz(library, "Queen/Jazz (Live)")
    with _without_musicbrainz(mass):
        await _sync(provider, library)
    assert release_by_tracks.await_count == 1

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=library.parse)):
        matched = await provider.get_track("Queen/Jazz/Jealousy.mp3")
        not_asked = await provider.get_track("Queen/Jazz (Live)/Jealousy.mp3")

    assert release_by_tracks.await_count == 1
    assert (matched.track_number, matched.mbid) == (3, _mbid("recording-Jealousy"))
    assert (not_asked.track_number, not_asked.mbid) == (0, None)
    assert QUEEN_MBID in {artist.mbid for artist in matched.album.artists}  # type: ignore[union-attr]
