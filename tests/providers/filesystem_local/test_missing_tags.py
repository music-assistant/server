"""Tests for the rules that fill what the tags of a file leave out from its album and folder."""

from __future__ import annotations

import pytest
from music_assistant_models.media_items import Artist, ItemMapping, ProviderMapping

from music_assistant.constants import VARIOUS_ARTISTS_MBID, VARIOUS_ARTISTS_NAME
from music_assistant.providers.filesystem_local.missing_tags import (
    TrackSummary,
    artist_from_folder,
    choose_album_artist,
    folder_album_file,
    folder_albums,
)


def _track(
    artist: str | None, number: int | None = None, folder: str = "Hits", album: str | None = "Hits"
) -> TrackSummary:
    """
    Return the summary of a track, without disc and album artist tags.

    :param artist: The main artist of the track.
    :param number: The track number.
    :param folder: The folder of the file.
    :param album: The album the tags of the file name.
    """
    return TrackSummary(
        album=album,
        main_artist=artist,
        disc=None,
        track=number,
        compilation=False,
        has_album_artist=False,
        title="Track",
        folder=folder,
    )


@pytest.mark.parametrize(
    ("artists", "expected"),
    [
        (["Queen", "Queen with Freddie"], "Queen"),
        (["Queen", "Queens of the Stone Age"], "Various Artists"),
        (["Queen & David Bowie", "Queen & David Bowie"], "Queen & David Bowie"),
        ([None, None], "Various Artists"),
        (["Queen", None], "Queen"),
    ],
)
def test_the_main_artist_of_all_tracks_is_the_album_artist(
    artists: list[str | None], expected: str
) -> None:
    """One artist all main artists start with at a word boundary is the album artist."""
    tracks = [_track(artist, number) for number, artist in enumerate(artists, start=1)]

    assert choose_album_artist(tracks[0], tracks).name == expected


def test_tracks_without_a_number_never_collide() -> None:
    """Only numbers that are set count, so tracks without one form a compilation."""
    tracks = [_track("ABBA"), _track("Queen")]

    choice = choose_album_artist(tracks[0], tracks)

    assert choice.various_artists
    assert not choice.per_artist


def test_two_artists_at_one_position_each_get_their_own_album() -> None:
    """Two artists holding the same track number have a same-named album each."""
    tracks = [_track("ABBA", 1), _track("ABBA", 2), _track("Queen", 1), _track("Queen", 2)]

    choice = choose_album_artist(tracks[2], tracks)

    assert choice.name == "Queen"
    assert choice.per_artist


def test_a_copy_of_a_track_does_not_split_a_compilation() -> None:
    """Two files of one artist at the same track number leave a compilation whole."""
    tracks = [_track("ABBA", 1), _track("Queen", 2), _track("Queen", 2), _track("Slade", 3)]

    choice = choose_album_artist(tracks[0], tracks)

    assert choice.various_artists
    assert not choice.per_artist


def test_disc_folders_without_disc_tags_do_not_collide() -> None:
    """Without disc tags, the same track number in two disc folders is not one position."""
    tracks = [_track("ABBA", 1, "Hits/CD1"), _track("Queen", 1, "Hits/CD2")]

    choice = choose_album_artist(tracks[0], tracks)

    assert choice.various_artists
    assert not choice.per_artist


@pytest.mark.parametrize(
    ("albums", "expected"),
    [
        # one file with an album tag is enough
        ({"Hits/1.mp3": "Hits", "Hits/2.mp3": None}, "Hits/1.mp3"),
        # albums are compared as step 1 compares them, the first file is taken
        ({"Hits/2.mp3": "Greatest Hits", "Hits/1.mp3": "greatest  hits!"}, "Hits/1.mp3"),
        # loose singles name no album, or each their own
        ({"Singles/a.mp3": None, "Singles/b.mp3": None}, None),
        ({"Singles/a.mp3": "A", "Singles/b.mp3": "B", "Singles/c.mp3": None}, None),
        ({}, None),
    ],
)
def test_the_album_all_tagged_files_of_a_folder_name(
    albums: dict[str, str | None], expected: str | None
) -> None:
    """A file without an album tag takes the album all tagged files of its folder name."""
    tracks = {path: _track("Queen", album=album) for path, album in albums.items()}

    assert folder_album_file(tracks) == expected


@pytest.mark.parametrize(
    ("albums", "expected"),
    [
        # albums are compared as step 1 compares them, each with its files in order
        (
            {"Mix/3.mp3": "Jazz", "Mix/1.mp3": "jazz!", "Mix/2.mp3": "News"},
            {"jazz": ["Mix/1.mp3", "Mix/3.mp3"], "news": ["Mix/2.mp3"]},
        ),
        # a file without an album tag is with the one album its folder gives
        ({"Hits/2.mp3": None, "Hits/1.mp3": "Hits"}, {"hits": ["Hits/1.mp3", "Hits/2.mp3"]}),
        (
            {"Mix/a.mp3": "A", "Mix/b.mp3": "B", "Mix/c.mp3": None},
            {"a": ["Mix/a.mp3"], "b": ["Mix/b.mp3"]},
        ),
        ({"Singles/a.mp3": None}, {}),
    ],
)
def test_the_files_of_each_album_of_a_folder(
    albums: dict[str, str | None], expected: dict[str, list[str]]
) -> None:
    """The files of a folder are grouped by the album they name or take from their folder."""
    tracks = {path: _track("Queen", album=album) for path, album in albums.items()}

    assert folder_albums(tracks) == expected


def _artist(name: str, folder: str | None, mbid: str | None = None) -> Artist:
    """
    Return an artist of a Local files source.

    :param name: The name of the artist.
    :param folder: The folder named after the artist, if any.
    :param mbid: The MusicBrainz id of the artist.
    """
    artist = Artist(
        item_id=folder or name,
        provider="filesystem_local--music",
        name=name,
        provider_mappings={
            ProviderMapping(
                item_id=folder or name,
                provider_domain="filesystem_local",
                provider_instance="filesystem_local--music",
                url=folder,
            )
        },
    )
    if mbid:
        artist.mbid = mbid
    return artist


@pytest.mark.parametrize(
    ("album_artists", "expected"),
    [
        ([_artist("Queen", "Queen")], "Queen"),
        ([_artist("Queen", None)], None),
        ([_artist("Queen", "Queen"), _artist("David Bowie", "David Bowie")], None),
        ([_artist(VARIOUS_ARTISTS_NAME, VARIOUS_ARTISTS_NAME)], None),
        ([_artist("VA", "VA", VARIOUS_ARTISTS_MBID)], None),
        ([ItemMapping(item_id="Queen", provider="filesystem_local--music", name="Queen")], None),
        ([], None),
    ],
)
def test_a_file_without_artist_takes_an_album_artist_with_a_folder(
    album_artists: list[Artist | ItemMapping], expected: str | None
) -> None:
    """The one album artist of an album is the artist of its files without one, with a folder."""
    assert artist_from_folder(album_artists) == expected
