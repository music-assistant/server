"""Tests for a folder of files without album tags recognised as a MusicBrainz release."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import ExternalID
from music_assistant_models.errors import RetriesExhausted

from music_assistant.constants import VARIOUS_ARTISTS_MBID
from music_assistant.controllers.metadata.constants import CONF_ENABLE_ONLINE_METADATA
from music_assistant.helpers.throttle_retry import RequestPriority, current_priority
from music_assistant.providers.filesystem_local.constants import (
    CACHE_CATEGORY_FOLDER_RELEASES,
    CACHE_CATEGORY_TRACK_SUMMARIES,
    CONF_REREAD_ALL_FILES_DUE,
)
from music_assistant.providers.filesystem_local.helpers import album_from_folder_name
from music_assistant.providers.filesystem_local.missing_tags import (
    TrackSummary,
    _from_cache,
    _unit_folder,
    album_question,
    release_question,
)
from music_assistant.providers.musicbrainz.models import MusicBrainzRelease
from music_assistant.providers.musicbrainz.provider import (
    ReleaseMatch,
    ReleaseTrack,
    TrackToMatch,
    pair_release_tracks,
)
from tests.providers.filesystem_local.test_album_artist_from_tracks import (
    INSTANCE_ID,
    PARSE_TAGS_TARGET,
    Library,
    _albums,
    _load_provider,
    _sync,
)

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant

QUEEN_MBID = "0383dadf-2a4e-4d10-a46a-e9e041da8eb3"
JAZZ_TITLES = ("Mustapha", "Fat Bottomed Girls", "Jealousy")
NEWS_TITLES = ("We Will Rock You", "We Are the Champions")
# Jazz on two discs, for the disc folders of an album folder
JAZZ_DISCS = (("Mustapha", "Fat Bottomed Girls"), ("Jealousy", "Bicycle Race"))


@pytest.fixture(name="library")
def library_fixture(tmp_path: Path) -> Library:
    """
    Provide an empty folder of dummy audio files.

    :param tmp_path: Temporary directory for the folder.
    """
    return Library(tmp_path)


def _mbid(name: str) -> str:
    """
    Return the MusicBrainz id of a test entity.

    :param name: The kind and name of the entity, such as "release-Jazz".
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _credit(*names_and_join_phrases: str) -> list[dict[str, Any]]:
    """
    Return an artist credit as MusicBrainz writes it, such as `_credit("Eno", " & ", "Byrne")`.

    Each artist has a MusicBrainz id of its name and a sort name that starts with its last word.

    :param names_and_join_phrases: Each credited name, followed by the join phrase after it.
    """
    names = names_and_join_phrases[::2]
    join_phrases = names_and_join_phrases[1::2]
    return [
        {
            "name": name,
            "joinphrase": join_phrases[index] if index < len(join_phrases) else "",
            "artist": {
                "id": _mbid(f"artist-{name}"),
                "name": name,
                "sort-name": ", ".join(reversed(name.rsplit(" ", 1))),
            },
        }
        for index, name in enumerate(names)
    ]


def _release(
    *discs: Sequence[str],
    title: str = "Jazz",
    artists: Sequence[tuple[str, str]] = (("Queen", QUEEN_MBID),),
    track_credits: Mapping[str, list[dict[str, Any]]] | None = None,
) -> MusicBrainzRelease:
    """
    Return a MusicBrainz release with discs of the given track titles.

    :param discs: The titles of the tracks of each disc, in release order; the Jazz tracks on one
        disc when none are given.
    :param title: The title of the release.
    :param artists: The name and MusicBrainz id of each artist the release is credited to.
    :param track_credits: The artist credit of a track by its title, when not that of the release.
    """
    release_credit = [
        {"name": name, "artist": {"id": mbid, "name": name, "sort-name": name}}
        for name, mbid in artists
    ]
    return MusicBrainzRelease.from_raw(
        {
            "id": _mbid(f"release-{title}"),
            "title": title,
            "date": "1978-11-10",
            "artist-credit": release_credit,
            "release-group": {
                "id": _mbid(f"group-{title}"),
                "title": title,
                "first-release-date": "1978-11-10",
            },
            "media": [
                {
                    "position": disc,
                    "tracks": [
                        {
                            "id": _mbid(f"track-{title}-{disc}-{number}"),
                            "number": str(number),
                            "position": number,
                            "title": track_title,
                            "artist-credit": (track_credits or {}).get(track_title, release_credit),
                            "recording": {
                                "id": _mbid(f"recording-{track_title}"),
                                "title": track_title,
                            },
                        }
                        for number, track_title in enumerate(titles, start=1)
                    ],
                }
                for disc, titles in enumerate(discs or (JAZZ_TITLES,), start=1)
            ],
        }
    )


def _musicbrainz_knows(*releases: MusicBrainzRelease, edition_certain: bool = True) -> Any:
    """
    Return a stand-in for `resolve_release_by_tracks` that knows the given releases.

    A release matches when its titles are the titles of the tracks asked for, ignoring case.

    :param releases: The releases MusicBrainz has.
    :param edition_certain: Whether no other edition fits the tracks as well.
    """

    async def _resolve(
        _album: str, _artist: str | None, tracks: Sequence[TrackToMatch]
    ) -> ReleaseMatch | None:
        # a sync asks MusicBrainz as background work
        assert current_priority() is RequestPriority.LOW
        for release in releases:
            by_title = {
                track.title.casefold(): ReleaseTrack(track, medium.position)
                for medium in release.media
                for track in medium.tracks
            }
            if sorted(by_title) == sorted(track.title.casefold() for track in tracks):
                return ReleaseMatch(
                    release,
                    tuple(by_title[track.title.casefold()] for track in tracks),
                    edition_certain,
                )
        return None

    return _resolve


def _musicbrainz_pairs(release: MusicBrainzRelease) -> Any:
    """
    Return a stand-in for `resolve_release_by_tracks` that pairs the tracks as MusicBrainz does.

    :param release: The one release MusicBrainz has, whatever the album and artist asked for.
    """

    async def _resolve(
        _album: str, _artist: str | None, tracks: Sequence[TrackToMatch]
    ) -> ReleaseMatch | None:
        paired = pair_release_tracks(release, tracks)
        return ReleaseMatch(release, tuple(paired), True) if paired else None

    return _resolve


def _add_discs(
    library: Library,
    discs: Sequence[Sequence[str]] = JAZZ_DISCS,
    folder: str = "Queen/Jazz",
    **tags: str,
) -> None:
    """
    Add files without album tags, by their title, in a disc folder `CD<n>` per disc.

    :param library: The folder of the source.
    :param discs: The titles of the files of each disc.
    :param folder: The album folder of the disc folders.
    :param tags: Tags every file gets as well.
    """
    for disc, titles in enumerate(discs, start=1):
        for title in titles:
            library.add(f"{folder}/CD{disc}/{title}.mp3", title=title, **tags)


@contextmanager
def _without_musicbrainz(mass: MusicAssistant) -> Iterator[None]:
    """
    Run a block as if the MusicBrainz provider is not loaded.

    :param mass: The server the provider is loaded on.
    """
    get_provider = mass.get_provider

    def _get_provider(key: str, *args: Any, **kwargs: Any) -> Any:
        return None if key == "musicbrainz" else get_provider(key, *args, **kwargs)

    with patch.object(mass, "get_provider", side_effect=_get_provider):
        yield


def _add_jazz(library: Library, folder: str = "Queen/Jazz", **tags: str) -> None:
    """
    Add the files of the Jazz release without album tags, by their title only.

    :param library: The folder of the source.
    :param folder: The folder to add the files to.
    :param tags: Tags every file gets as well.
    """
    for title in JAZZ_TITLES:
        library.add(f"{folder}/{title}.mp3", title=title, **tags)


async def _track(mass: MusicAssistant, path: str) -> dict[str, Any]:
    """
    Return what the library track of a file says about its album.

    :param mass: The server that holds the library.
    :param path: The path of the file in the folder of the source.
    """
    track = await mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID)
    assert track is not None
    return {
        "album": track.album.name if track.album else None,
        "disc": track.disc_number,
        "track": track.track_number,
        "mbid": track.mbid,
        "artists": [artist.name for artist in track.artists],
    }


async def _track_artists(mass: MusicAssistant, path: str) -> list[tuple[str, str | None]]:
    """
    Return the name and MusicBrainz id of each artist of the library track of a file.

    :param mass: The server that holds the library.
    :param path: The path of the file in the folder of the source.
    """
    track = await mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID)
    assert track is not None
    artists = [await mass.music.artists.get_library_item(item.item_id) for item in track.artists]
    return [(artist.name, artist.mbid) for artist in artists]


async def _track_album_id(mass: MusicAssistant, path: str = "Queen/Jazz/Mustapha.mp3") -> str:
    """
    Return the library id of the album of the library track of a file.

    :param mass: The server that holds the library.
    :param path: The path of the file in the folder of the source.
    """
    track = await mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID)
    assert track is not None
    assert track.album is not None
    return str(track.album.item_id)


def _summary(
    album: str | None = None,
    artist: str | None = None,
    title: str = "Track",
    track: int | None = None,
    disc: int | None = None,
) -> TrackSummary:
    """
    Return the summary of one file.

    :param album: The album tag of the file.
    :param artist: The main artist of the file.
    :param title: The title of the file.
    :param track: The track number of the file.
    :param disc: The disc number of the file.
    """
    return TrackSummary(
        album=album,
        main_artist=artist,
        disc=disc,
        track=track,
        compilation=False,
        has_album_artist=False,
        title=title,
        folder="",
        duration=180.0,
    )


@pytest.mark.parametrize(
    ("dirname", "expected"),
    [
        ("Jazz", ("Jazz", None)),
        ("1978 - Jazz", ("Jazz", None)),
        ("(1978) Jazz", ("Jazz", None)),
        ("Jazz (1978)", ("Jazz", None)),
        ("Jazz [1978]", ("Jazz", None)),
        ("Jazz - 1978", ("Jazz", None)),
        ("Queen - Jazz", ("Jazz", "Queen")),
        ("Queen - 1978 - Jazz", ("Jazz", "Queen")),
        ("Queen - Jazz (1978)", ("Jazz", "Queen")),
        ("1984", ("1984", None)),
        ("(1984)", ("(1984)", None)),
    ],
)
def test_the_album_and_artist_a_folder_name_gives(
    dirname: str, expected: tuple[str, str | None]
) -> None:
    """A year in front or behind is left out, and "Artist - Album" gives the artist."""
    assert album_from_folder_name(dirname) == expected


@pytest.mark.parametrize(
    ("folder", "artists", "expected"),
    [
        # the main artist the files share, also of a duet
        ("Music/Jazz", ["Queen", "Queen"], ("Jazz", "Queen", False)),
        ("Music/Jazz", ["Queen", "Queen & David Bowie"], ("Jazz", "Queen", False)),
        ("Music/Jazz", ["Queen", None], ("Jazz", "Queen", False)),
        # files of several artists: no artist, not even one from a folder name
        ("Queen - Hits", ["ABBA", "Queen"], ("Hits", None, False)),
        # without an artist in the files, the artist of the folder name, else the parent folder
        ("Queen - Jazz (1978)", [None, None], ("Jazz", "Queen", True)),
        ("Queen/1978 - Jazz", [None, None], ("Jazz", "Queen", True)),
        ("Jazz", [None, None], ("Jazz", None, False)),
        # a volume belongs to the album name
        ("Music/Hits Vol. 2", ["Queen", "Queen"], ("Hits Vol. 2", "Queen", False)),
    ],
)
def test_the_search_keys_of_a_folder(
    folder: str, artists: list[str | None], expected: tuple[str, str | None, bool]
) -> None:
    """The album comes from the folder name, the artist from the files or else folder names."""
    tracks = {
        f"{folder}/{number}.mp3": _summary(artist=artist, title=f"Track {number}")
        for number, artist in enumerate(artists, start=1)
    }

    question = release_question(folder, tracks)

    assert question is not None
    assert (question.album, question.artist, question.artist_from_folder) == expected
    assert question.filenames == ("1.mp3", "2.mp3")
    assert question.tracks == (
        TrackToMatch("Track 1", 180.0, None, None),
        TrackToMatch("Track 2", 180.0, None, None),
    )


@pytest.mark.parametrize(
    ("folder", "tracks"),
    [
        ("", {"1.mp3": _summary(), "2.mp3": _summary()}),
        ("CD1", {"CD1/1.mp3": _summary(), "CD1/2.mp3": _summary()}),
        ("Jazz (Disc 2)", {"Jazz (Disc 2)/1.mp3": _summary(), "Jazz (Disc 2)/2.mp3": _summary()}),
        ("Jazz", {"Jazz/1.mp3": _summary()}),
        ("Jazz", {"Jazz/1.mp3": _summary(), "Jazz/2.mp3": _summary(album="Jazz")}),
    ],
    ids=[
        "root",
        "disc folder under the root",
        "a disc in the folder name",
        "one file",
        "an album tag",
    ],
)
def test_folders_that_are_no_candidate(folder: str, tracks: dict[str, TrackSummary]) -> None:
    """The root, a disc folder without album folder, a single file and an album tag ask nothing."""
    assert release_question(folder, tracks) is None


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Other"},
        {"track": 2},
        {"album": None, "artist": "ABBA"},
    ],
)
def test_the_fingerprint_follows_the_question(change: dict[str, Any]) -> None:
    """The same files give the same fingerprint, and another title, number or artist another."""
    tracks = {"Jazz/1.mp3": _summary(track=1), "Jazz/2.mp3": _summary(title="Two", track=2)}
    fingerprint = release_question("Jazz", tracks).fingerprint  # type: ignore[union-attr]
    assert release_question("Jazz", dict(tracks)).fingerprint == fingerprint  # type: ignore[union-attr]

    changed = {**tracks, "Jazz/1.mp3": _summary(**{"track": 1, **change})}

    assert release_question("Jazz", changed).fingerprint != fingerprint  # type: ignore[union-attr]
    assert release_question("Other", tracks).fingerprint != fingerprint  # type: ignore[union-attr]
    renamed = {"Jazz/3.mp3" if path == "Jazz/1.mp3" else path: s for path, s in tracks.items()}
    assert release_question("Jazz", renamed).fingerprint != fingerprint  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("Queen/Jazz/CD1", "Queen/Jazz"),
        ("Queen/Jazz/Disc 2 - Bonus", "Queen/Jazz"),
        ("Queen/Jazz", "Queen/Jazz"),
        ("Queen/Hits/Vol. 2", "Queen/Hits/Vol. 2"),
        ("Queen/Jazz CD1", "Queen/Jazz CD1"),
        ("CD1", "CD1"),
        ("", ""),
    ],
)
def test_the_album_folder_of_a_folder(folder: str, expected: str) -> None:
    """A disc folder belongs to its parent, any other folder is an album folder of its own."""
    assert _unit_folder(folder) == expected


def test_the_question_of_an_album_folder_holds_its_disc_folders() -> None:
    """Files are named in the album folder, and take the disc their disc folder numbers."""
    tracks = {
        "Jazz/Mustapha.mp3": _summary(title="Mustapha"),
        "Jazz/CD2/Jealousy.mp3": _summary(title="Jealousy"),
        # a disc number of its own wins over that of its folder
        "Jazz/Disc 2 - Bonus/Bicycle Race.mp3": _summary(title="Bicycle Race", disc=3),
    }

    question = release_question("Jazz", tracks)

    assert question is not None
    assert question.filenames == (
        "CD2/Jealousy.mp3",
        "Disc 2 - Bonus/Bicycle Race.mp3",
        "Mustapha.mp3",
    )
    assert [track.disc_number for track in question.tracks] == [2, 3, None]


def test_the_question_of_a_folder_without_disc_folders_is_unchanged() -> None:
    """A folder without disc folders asks the question its outcome was stored with before."""
    tracks = {
        "Queen/Jazz/01 Mustapha.mp3": _summary(artist="Queen", title="Mustapha", track=1),
        "Queen/Jazz/02 Fat Bottomed Girls.mp3": _summary(
            album="Jazz", artist="ABBA", title="Fat Bottomed Girls", track=2, disc=1
        ),
        "Queen/Jazz/Jealousy.mp3": _summary(artist="Queen", title="Jealousy"),
    }
    without_album = {path: replace(summary, album=None) for path, summary in tracks.items()}
    with_album = {path: replace(summary, album="jazz") for path, summary in tracks.items()}

    folder_question = release_question("Queen/Jazz", without_album)
    album_tag_question = album_question("Queen/Jazz", with_album, {"Queen/Jazz/Jealousy.mp3"})

    assert folder_question is not None
    assert album_tag_question is not None
    filenames = ("01 Mustapha.mp3", "02 Fat Bottomed Girls.mp3", "Jealousy.mp3")
    assert folder_question.filenames == album_tag_question.filenames == filenames
    # as computed before album folders held their disc folders
    assert (
        folder_question.fingerprint
        == "f9e560096c856f25d9823b4a1401a226c9638f28deb709e4d0ba04613c83cf22"
    )
    assert (
        album_tag_question.fingerprint
        == "a806df05f1d81476e965f423dd821237963174f1cefffc08b3e293f437cac4f9"
    )


def test_a_folder_number_tells_a_title_on_two_discs_apart() -> None:
    """MusicBrainz pairs a title the release has on two discs only by the disc of its folder."""
    release = _release(("Intro", "Mustapha"), ("Intro", "Jealousy"))
    tracks = {
        f"Jazz/CD{disc}/{title}.mp3": _summary(title=title, track=number)
        for disc, titles in enumerate((("Intro", "Mustapha"), ("Intro", "Jealousy")), start=1)
        for number, title in enumerate(titles, start=1)
    }
    question = release_question("Jazz", tracks)
    assert question is not None
    without_folder_discs = [track._replace(disc_number=None) for track in question.tracks]

    paired = pair_release_tracks(release, question.tracks)

    assert pair_release_tracks(release, without_folder_discs) is None
    assert paired is not None
    assert [
        (filename, track.medium_position, track.track.position)
        for filename, track in zip(question.filenames, paired, strict=True)
    ] == [
        ("CD1/Intro.mp3", 1, 1),
        ("CD1/Mustapha.mp3", 1, 2),
        ("CD2/Intro.mp3", 2, 1),
        ("CD2/Jealousy.mp3", 2, 2),
    ]


def test_a_summary_of_an_older_layout_is_read_again() -> None:
    """A cache entry without title and duration reads as no summary, so its file is read again."""
    assert _from_cache(["1", None, "Queen", None, 1, False, False, True], "Jazz") is None


async def test_a_match_gives_the_files_one_album(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """All files of the folder get the release, numbers and recording ids only where missing."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    _add_jazz(library)
    # a track number of its own wins over that of the release
    library.change("Queen/Jazz/Jealousy.mp3", title="Jealousy", track="9")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert await _track(mass, "Queen/Jazz/Mustapha.mp3") == {
        "album": "Jazz",
        "disc": 1,
        "track": 1,
        "mbid": _mbid("recording-Mustapha"),
        "artists": ["Queen"],
    }
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["track"] == 9
    album = await mass.music.albums.get_library_item(await _track_album_id(mass))
    assert album.mbid == _mbid("release-Jazz")
    assert album.get_external_id(ExternalID.MB_RELEASEGROUP) == _mbid("group-Jazz")
    assert album.year == 1978
    artist = await mass.music.artists.get_library_item(album.artists[0].item_id)
    assert artist.mbid == QUEEN_MBID
    # one question for the whole folder, with the artist of the parent folder first
    release_by_tracks.assert_awaited_once()
    assert release_by_tracks.await_args_list[0].args[:2] == ("Jazz", "Queen")


async def test_the_release_is_left_out_when_the_edition_is_uncertain(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Without a certain edition the album gets the release group, not the release."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release(), edition_certain=False)
    _add_jazz(library)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    album = await mass.music.albums.get_library_item(await _track_album_id(mass))
    assert album.mbid is None
    assert album.get_external_id(ExternalID.MB_RELEASEGROUP) == _mbid("group-Jazz")
    assert album.year == 1978


async def test_a_match_gives_the_titles_and_artists_the_tags_lack(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A title read from a file name and a missing artist come from the release track."""
    release_by_tracks.side_effect = _musicbrainz_knows(
        _release(track_credits={"Mustapha": _credit("Brian Eno", " & ", "David Byrne")})
    )
    library.add("Queen/Jazz/01 - mustapha.mp3", title="")
    library.add("Queen/Jazz/02 - fat bottomed girls.mp3", title="")
    # a title tag of its own wins over that of the release
    library.add("Queen/Jazz/03 - jealousy.mp3", title="jealousy")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": ["Fat Bottomed Girls", "Mustapha", "jealousy"]}
    assert await _track_artists(mass, "Queen/Jazz/01 - mustapha.mp3") == [
        ("Brian Eno", _mbid("artist-Brian Eno")),
        ("David Byrne", _mbid("artist-David Byrne")),
    ]
    track = await mass.music.tracks.get_library_item_by_prov_id(
        "Queen/Jazz/01 - mustapha.mp3", INSTANCE_ID
    )
    assert track is not None
    assert track.get_external_id(ExternalID.MB_TRACK) == _mbid("track-Jazz-1-1")
    artist = await mass.music.artists.get_library_item(track.artists[0].item_id)
    assert artist.sort_name == "Eno, Brian"
    assert await _track_artists(mass, "Queen/Jazz/03 - jealousy.mp3") == [("Queen", QUEEN_MBID)]


@pytest.mark.parametrize(
    ("artist_tags", "credit", "expected"),
    [
        (
            {"artist": "brian eno;david byrne"},
            _credit("Brian Eno", " & ", "David Byrne"),
            [
                ("brian eno", _mbid("artist-Brian Eno")),
                ("david byrne", _mbid("artist-David Byrne")),
            ],
        ),
        (
            {"artist": "Brian Eno & David Byrne"},
            _credit("Brian Eno", "—", "David Byrne"),
            [
                ("Brian Eno", _mbid("artist-Brian Eno")),
                ("David Byrne", _mbid("artist-David Byrne")),
            ],
        ),
        (
            {"artist": "Earth, Wind & Fire"},
            _credit("Earth, Wind & Fire"),
            [("Earth, Wind & Fire", _mbid("artist-Earth, Wind & Fire"))],
        ),
        (
            {"artist": "Brian Eno"},
            _credit("Brian Eno", " & ", "David Byrne"),
            [("Brian Eno", None)],
        ),
        (
            {"artist": "Brian Eno & David Byrne", "musicbrainzartistid": _mbid("artist-tagged")},
            _credit("Brian Eno", " & ", "David Byrne"),
            [("Brian Eno & David Byrne", _mbid("artist-tagged"))],
        ),
    ],
    ids=[
        "the credited artists one by one",
        "the credit as one text",
        "a band credited as one artist",
        "other artists than the credit",
        "artist ids of its own",
    ],
)
async def test_an_artist_tag_takes_the_ids_of_the_credit_it_names(
    mass: MusicAssistant,
    library: Library,
    release_by_tracks: AsyncMock,
    artist_tags: dict[str, str],
    credit: list[dict[str, Any]],
    expected: list[tuple[str, str | None]],
) -> None:
    """An artist tag without ids that is the credit of its release track gets its artists."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release(track_credits={"Mustapha": credit}))
    _add_jazz(library)
    library.change("Queen/Jazz/Mustapha.mp3", title="Mustapha", **artist_tags)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert await _track_artists(mass, "Queen/Jazz/Mustapha.mp3") == expected


async def test_a_compilation_on_two_discs_is_one_stable_album(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Files of several artists on the same track numbers land on one album, also later."""
    release_by_tracks.side_effect = _musicbrainz_knows(
        _release(
            ("Waterloo", "Bohemian Rhapsody"),
            ("Heart of Glass", "Run Run Run"),
            title="Hits",
            artists=(("Various Artists", VARIOUS_ARTISTS_MBID),),
        )
    )
    # two discs in one folder without disc tags: each track number is taken twice
    library.add("Hits/Waterloo.mp3", title="Waterloo", artist="ABBA", track="1")
    library.add("Hits/Bohemian Rhapsody.mp3", title="Bohemian Rhapsody", artist="Queen", track="2")
    library.add("Hits/Heart of Glass.mp3", title="Heart of Glass", artist="Blondie", track="1")
    library.add("Hits/Run Run Run.mp3", title="Run Run Run", artist="Slade", track="2")
    provider = await _load_provider(mass, library)
    expected = {
        "Hits / Various Artists": [
            "Bohemian Rhapsody",
            "Heart of Glass",
            "Run Run Run",
            "Waterloo",
        ]
    }

    for _ in range(3):
        await _sync(provider, library)
        assert await _albums(mass) == expected

    assert await _track(mass, "Hits/Heart of Glass.mp3") == {
        "album": "Hits",
        "disc": 2,
        "track": 1,
        "mbid": _mbid("recording-Heart of Glass"),
        "artists": ["Blondie"],
    }
    # the parent of the folder is the root and the files name several artists
    release_by_tracks.assert_awaited_once()
    assert release_by_tracks.await_args_list[0].args[:2] == ("Hits", None)


async def test_an_artist_from_a_folder_name_is_asked_without_as_well(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """An artist read from a folder name that gives no match is left out of a second question."""
    jazz = _musicbrainz_knows(_release())

    async def _resolve_without_artist(
        album: str, artist: str | None, tracks: Sequence[TrackToMatch]
    ) -> ReleaseMatch | None:
        return None if artist else await jazz(album, artist, tracks)

    release_by_tracks.side_effect = _resolve_without_artist
    _add_jazz(library, "Downloads/Jazz")
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert [call.args[:2] for call in release_by_tracks.await_args_list] == [
        ("Jazz", "Downloads"),
        ("Jazz", None),
    ]


async def test_a_folder_with_an_album_tag_is_no_candidate(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A folder where one file has an album tag is left to that tag."""
    # with all their other tags, so the album leaves no gap to ask MusicBrainz about either
    for number, title in enumerate(JAZZ_TITLES, start=1):
        library.add(f"Queen/Jazz/{title}.mp3", title=title, artist="Queen", track=str(number))
    library.change(
        "Queen/Jazz/Mustapha.mp3", title="Mustapha", artist="Queen", track="1", album="Jazz"
    )
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    release_by_tracks.assert_not_awaited()
    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}


async def test_no_match_changes_nothing(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Files MusicBrainz has no release for, or not all of a release, get no album."""
    # the release has a track more than the folder
    release_by_tracks.side_effect = _musicbrainz_knows(_release((*JAZZ_TITLES, "Bicycle Race")))
    _add_jazz(library)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {}
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["album"] is None


async def test_musicbrainz_that_cannot_be_asked_is_asked_at_the_next_sync(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A failed question stores nothing, stops asking in this sync, and is asked again later."""
    release_by_tracks.side_effect = RetriesExhausted("offline")
    _add_jazz(library)
    for title in NEWS_TITLES:
        library.add(f"Queen/News of the World/{title}.mp3", title=title)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {}
    release_by_tracks.assert_awaited_once()

    release_by_tracks.reset_mock(side_effect=True)
    release_by_tracks.side_effect = _musicbrainz_knows(
        _release(), _release(NEWS_TITLES, title="News of the World")
    )

    # the files are read again for the album both folders are now
    assert len(await _sync(provider, library)) == len(JAZZ_TITLES) + len(NEWS_TITLES)
    assert await _albums(mass) == {
        "Jazz / Queen": sorted(JAZZ_TITLES),
        "News of the World / Queen": sorted(NEWS_TITLES),
    }
    assert release_by_tracks.await_count == 2


async def test_a_folder_that_changed_while_musicbrainz_was_down_is_settled_later(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A file that changed while MusicBrainz could not be asked gets the album back later."""
    jazz = _musicbrainz_knows(_release())
    release_by_tracks.side_effect = jazz
    _add_jazz(library, artist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    library.change("Queen/Jazz/Mustapha.mp3", title="Mustapha", artist="Queen", track="1")
    release_by_tracks.side_effect = RetriesExhausted("offline")

    assert await _sync(provider, library) == ["Mustapha.mp3"]
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["album"] is None
    assert (await _track(mass, "Queen/Jazz/Jealousy.mp3"))["album"] == "Jazz"

    # the same release as before, but the file read meanwhile lacks it
    release_by_tracks.side_effect = jazz
    assert await _sync(provider, library) == sorted(f"{title}.mp3" for title in JAZZ_TITLES)
    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert release_by_tracks.await_count == 3
    assert await _sync(provider, library) == []


async def test_an_existing_library_gets_the_albums_at_the_next_sync(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Library tracks without an album are asked for, and only the matched files read again."""
    _add_jazz(library)
    library.add("Singles/Waterloo.mp3", title="Waterloo", artist="ABBA")
    library.add("Singles/Heart of Glass.mp3", title="Heart of Glass", artist="Blondie")
    provider = await _load_provider(mass, library)
    with _without_musicbrainz(mass):
        await _sync(provider, library)
    assert await _albums(mass) == {}
    release_by_tracks.side_effect = _musicbrainz_knows(_release())

    assert await _sync(provider, library) == sorted(f"{title}.mp3" for title in JAZZ_TITLES)

    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert release_by_tracks.await_count == 2
    # both outcomes are kept: nothing is asked or read again
    assert await _sync(provider, library) == []
    assert release_by_tracks.await_count == 2


async def test_a_split_artist_tag_takes_the_sort_names_of_the_credit(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Sort names in the tags that are not one for each credited artist give way to the credit's."""
    release_by_tracks.side_effect = _musicbrainz_knows(
        _release(track_credits={"Mustapha": _credit("Brian Eno", " & ", "David Byrne")})
    )
    _add_jazz(library)
    library.change(
        "Queen/Jazz/Mustapha.mp3",
        title="Mustapha",
        artist="Brian Eno & David Byrne",
        artistsort="Eno, Brian & Byrne, David",
    )
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    track = await mass.music.tracks.get_library_item_by_prov_id(
        "Queen/Jazz/Mustapha.mp3", INSTANCE_ID
    )
    assert track is not None
    artists = [await mass.music.artists.get_library_item(item.item_id) for item in track.artists]
    assert [artist.sort_name for artist in artists] == ["Eno, Brian", "Byrne, David"]


async def test_a_release_stored_without_titles_is_asked_again_when_a_file_is_read(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A release stored without titles and artists stays valid until a sync reads one of its files."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    _add_jazz(library)
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    stored = await provider.cache.get(
        "Queen/Jazz", provider=INSTANCE_ID, category=CACHE_CATEGORY_FOLDER_RELEASES
    )
    for release_file in stored["release"]["files"].values():
        for key in ("title", "artists", "release_track_id"):
            del release_file[key]
    await provider.cache.set(
        "Queen/Jazz", stored, provider=INSTANCE_ID, category=CACHE_CATEGORY_FOLDER_RELEASES
    )

    # no file to read: the release stays as it is and nothing is asked
    assert await _sync(provider, library) == []
    assert release_by_tracks.await_count == 1

    # a file that is read keeps the album while MusicBrainz cannot be asked
    release_by_tracks.side_effect = RetriesExhausted("offline")
    library.change("Queen/Jazz/Mustapha.mp3", title="Mustapha", genre="Rock")
    assert await _sync(provider, library) == ["Mustapha.mp3"]
    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert release_by_tracks.await_count == 2

    # the answer reads all files of the folder again, once
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    library.change("Queen/Jazz/Mustapha.mp3", title="Mustapha", genre="Pop")
    assert await _sync(provider, library) == sorted(f"{title}.mp3" for title in JAZZ_TITLES)
    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert release_by_tracks.await_count == 3
    assert await _sync(provider, library) == []
    assert release_by_tracks.await_count == 3


async def test_a_folder_follows_its_outcome(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A folder is asked again when it changes, and all its files follow a new outcome."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    # with the artist in their tags, the files ask one question each time
    library.add("Queen/Jazz/Mustapha.mp3", title="Mustapha", artist="Queen")
    library.add("Queen/Jazz/Jealousy.mp3", title="Jealousy", artist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {}
    assert release_by_tracks.await_count == 1

    # the missing file makes the folder the release, and the other files follow
    library.add("Queen/Jazz/Fat Bottomed Girls.mp3", title="Fat Bottomed Girls", artist="Queen")
    assert await _sync(provider, library) == sorted(f"{title}.mp3" for title in JAZZ_TITLES)
    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert release_by_tracks.await_count == 2

    # a file that goes makes the folder no release, and the other files leave the album
    library.remove("Queen/Jazz/Jealousy.mp3")
    assert await _sync(provider, library) == ["Fat Bottomed Girls.mp3", "Mustapha.mp3"]
    assert await _albums(mass) == {}
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["album"] is None
    assert release_by_tracks.await_count == 3

    # the outcome is kept: nothing is asked or read again
    assert await _sync(provider, library) == []
    assert release_by_tracks.await_count == 3


async def test_reading_all_files_again_asks_again_for_a_folder_without_release(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A folder MusicBrainz had no release for is only asked again when all files are read again."""
    _add_jazz(library, artist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    await _sync(provider, library)
    assert await _albums(mass) == {}
    release_by_tracks.assert_awaited_once()

    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)
    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    assert release_by_tracks.await_count == 2


async def test_reading_all_files_again_keeps_a_release_musicbrainz_gave(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A recognised folder keeps its album when all files are read again, whatever MusicBrainz."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    _add_jazz(library, artist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    release_by_tracks.reset_mock(side_effect=True)
    release_by_tracks.side_effect = RetriesExhausted("offline")

    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)
    assert len(await _sync(provider, library)) == len(JAZZ_TITLES)

    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}
    release_by_tracks.assert_not_awaited()


async def test_online_metadata_off_asks_nothing(
    mass: MusicAssistant,
    library: Library,
    release_by_tracks: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With online metadata turned off, MusicBrainz is not asked."""
    get_value = mass.metadata.config.get_value
    monkeypatch.setattr(
        mass.metadata.config,
        "get_value",
        lambda key, *args: False if key == CONF_ENABLE_ONLINE_METADATA else get_value(key, *args),
    )
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    _add_jazz(library)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)
    await _sync(provider, library)

    release_by_tracks.assert_not_awaited()
    assert await _albums(mass) == {}


async def test_outside_a_sync_only_a_kept_outcome_counts(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Reading a file outside a sync never asks MusicBrainz, but uses what a sync found."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release())
    _add_jazz(library)
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    # a folder a sync could not ask for yet
    _add_jazz(library, "Queen/Jazz (Live)")
    with _without_musicbrainz(mass):
        await _sync(provider, library)
    assert release_by_tracks.await_count == 1

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=library.parse)):
        matched = await provider.get_track("Queen/Jazz/Mustapha.mp3")
        not_asked = await provider.get_track("Queen/Jazz (Live)/Mustapha.mp3")

    assert release_by_tracks.await_count == 1
    assert matched.album is not None
    assert matched.album.name == "Jazz"
    assert matched.track_number == 1
    assert not_asked.album is None


async def test_an_old_summaries_entry_is_read_again(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A folder whose summaries are cached in an older layout has its files read again."""
    _add_jazz(library)
    provider = await _load_provider(mass, library)
    with _without_musicbrainz(mass):
        await _sync(provider, library)
    old_entries = {
        f"{title}.mp3": [
            (await provider.resolve(f"Queen/Jazz/{title}.mp3")).checksum,
            None,
            None,
            None,
            None,
            False,
            False,
            True,
        ]
        for title in JAZZ_TITLES
    }
    await provider.cache.set(
        "Queen/Jazz", old_entries, provider=INSTANCE_ID, category=CACHE_CATEGORY_TRACK_SUMMARIES
    )
    release_by_tracks.side_effect = _musicbrainz_knows(_release())

    # read once for the summaries of the folder, and once more as files of the album
    assert len(await _sync(provider, library)) == 2 * len(JAZZ_TITLES)

    assert await _albums(mass) == {"Jazz / Queen": sorted(JAZZ_TITLES)}


async def test_the_disc_folders_of_an_album_folder_are_one_release(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Disc folders without album tags are asked as one album, their discs from their names."""
    discs = (("Intro", "Mustapha"), ("Intro", "Jealousy"))
    release_by_tracks.side_effect = _musicbrainz_pairs(_release(*discs))
    _add_discs(library, discs)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": ["Intro", "Intro", "Jealousy", "Mustapha"]}
    assert await _track(mass, "Queen/Jazz/CD2/Intro.mp3") == {
        "album": "Jazz",
        "disc": 2,
        "track": 1,
        "mbid": _mbid("recording-Intro"),
        "artists": ["Queen"],
    }
    release_by_tracks.assert_awaited_once()
    album, artist, tracks = release_by_tracks.await_args_list[0].args
    assert (album, artist) == ("Jazz", "Queen")
    assert [track.disc_number for track in tracks] == [1, 1, 2, 2]
    stored = await provider.cache.get(
        "Queen/Jazz", provider=INSTANCE_ID, category=CACHE_CATEGORY_FOLDER_RELEASES
    )
    assert sorted(stored["release"]["files"]) == [
        "CD1/Intro.mp3",
        "CD1/Mustapha.mp3",
        "CD2/Intro.mp3",
        "CD2/Jealousy.mp3",
    ]


async def test_an_album_folder_with_files_and_a_disc_folder_is_one_release(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """The files of the album folder itself and those of its disc folder make up the release."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release(*JAZZ_DISCS))
    for title in JAZZ_DISCS[0]:
        library.add(f"Queen/Jazz/{title}.mp3", title=title)
    for title in JAZZ_DISCS[1]:
        library.add(f"Queen/Jazz/CD2/{title}.mp3", title=title)
    provider = await _load_provider(mass, library)

    await _sync(provider, library)

    assert await _albums(mass) == {"Jazz / Queen": sorted(sum(JAZZ_DISCS, ()))}
    assert (await _track(mass, "Queen/Jazz/Mustapha.mp3"))["disc"] == 1
    assert (await _track(mass, "Queen/Jazz/CD2/Bicycle Race.mp3"))["disc"] == 2
    release_by_tracks.assert_awaited_once()


async def test_a_change_in_one_disc_folder_asks_and_reads_the_whole_album(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """A file that comes to one disc folder asks the album again and reads the other disc too."""
    release_by_tracks.side_effect = _musicbrainz_knows(_release(*JAZZ_DISCS))
    # with the artist in their tags, the files ask one question each time
    _add_discs(library, (JAZZ_DISCS[0], JAZZ_DISCS[1][:1]), artist="Queen")
    provider = await _load_provider(mass, library)
    await _sync(provider, library)
    assert await _albums(mass) == {}
    assert release_by_tracks.await_count == 1

    library.add("Queen/Jazz/CD2/Bicycle Race.mp3", title="Bicycle Race", artist="Queen")

    assert await _sync(provider, library) == sorted(f"{title}.mp3" for title in sum(JAZZ_DISCS, ()))
    assert await _albums(mass) == {"Jazz / Queen": sorted(sum(JAZZ_DISCS, ()))}
    assert (await _track(mass, "Queen/Jazz/CD1/Mustapha.mp3"))["track"] == 1
    assert release_by_tracks.await_count == 2
    assert await _sync(provider, library) == []
    assert release_by_tracks.await_count == 2


async def test_an_existing_library_gets_the_album_of_its_disc_folders(
    mass: MusicAssistant, library: Library, release_by_tracks: AsyncMock
) -> None:
    """Disc folders with an outcome of their own get the release of their album folder."""
    _add_discs(library)
    provider = await _load_provider(mass, library)
    with _without_musicbrainz(mass):
        await _sync(provider, library)
    # a disc folder alone was no question
    for disc in ("CD1", "CD2"):
        await provider.cache.set(
            f"Queen/Jazz/{disc}",
            {"question": "", "release": None},
            provider=INSTANCE_ID,
            category=CACHE_CATEGORY_FOLDER_RELEASES,
        )
    release_by_tracks.side_effect = _musicbrainz_knows(_release(*JAZZ_DISCS))

    assert await _sync(provider, library) == sorted(f"{title}.mp3" for title in sum(JAZZ_DISCS, ()))

    assert await _albums(mass) == {"Jazz / Queen": sorted(sum(JAZZ_DISCS, ()))}
    release_by_tracks.assert_awaited_once()
    assert await _sync(provider, library) == []
    release_by_tracks.assert_awaited_once()
