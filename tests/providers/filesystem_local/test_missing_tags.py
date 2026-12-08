"""Tests for the rule that picks the album artist of a file from the tracks of its album."""

from __future__ import annotations

import pytest

from music_assistant.providers.filesystem_local.missing_tags import (
    TrackSummary,
    choose_album_artist,
)


def _track(artist: str | None, number: int | None = None, folder: str = "Hits") -> TrackSummary:
    """
    Return the summary of a track of the album "Hits", without disc and album artist tags.

    :param artist: The main artist of the track.
    :param number: The track number.
    :param folder: The folder of the file.
    """
    return TrackSummary(
        album="Hits",
        main_artist=artist,
        disc=None,
        track=number,
        compilation=False,
        has_album_artist=False,
        has_title=True,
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
