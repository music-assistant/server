"""Tests for the rule that picks the album artist of a file from the tracks of its album."""

from __future__ import annotations

import pytest

from music_assistant.providers.filesystem_local.missing_tags import (
    TrackSummary,
    choose_album_artist,
)


def _track(artist: str | None, number: int | None = None) -> TrackSummary:
    """
    Return the summary of a track of the album "Hits".

    :param artist: The main artist of the track.
    :param number: The track number.
    """
    return TrackSummary(
        album="Hits", main_artist=artist, disc=None, track=number, compilation=False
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
