"""Tests for turning what MPD reports into media items."""

from __future__ import annotations

import pytest
from music_assistant_models.enums import ContentType, ExternalID
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Album

from music_assistant.providers.mpd_library.parsers import (
    ALBUM_IMAGE_PREFIX,
    SongParser,
    album_id,
    split_album_id,
)

PARSER = SongParser("mpd_library--test", "mpd_library")
MBID = "3b2d3a1c-3d4e-4f50-8a6b-7c8d9e0f1a2b"


def test_a_tagged_song_becomes_a_track_with_album_and_artists() -> None:
    """The tags of a song give the track, its album with album artist, and its artists."""
    track = PARSER.track(
        {
            "file": "A/B/01.flac",
            "last-modified": "2026-01-01T00:00:00Z",
            "format": "48000:24:2",
            "title": "Song",
            "artist": "Singer feat. Guest",
            "albumartist": "Singer",
            "album": "Record",
            "track": "3/12",
            "disc": "2/2",
            "date": "1999-05-01",
            "genre": ["Rock", "Pop"],
            "musicbrainz_albumid": MBID,
            "duration": "201.5",
        }
    )

    assert (track.item_id, track.name, track.track_number, track.disc_number) == (
        "A/B/01.flac",
        "Song",
        3,
        2,
    )
    assert track.duration == 201.5
    assert [artist.name for artist in track.artists] == ["Singer", "Guest"]
    assert track.metadata.genres == {"Rock", "Pop"}
    mapping = next(iter(track.provider_mappings))
    assert mapping.details == "2026-01-01T00:00:00Z"
    assert mapping.audio_format.content_type == ContentType.FLAC
    assert (mapping.audio_format.sample_rate, mapping.audio_format.bit_depth) == (48000, 24)
    assert isinstance(track.album, Album)
    assert track.album.item_id == "Singer/Record"
    assert track.album.year == 1999
    assert track.album.get_external_id(ExternalID.MB_ALBUM) == MBID
    assert [artist.name for artist in track.album.artists] == ["Singer"]
    assert track.album.image is not None
    assert track.album.image.path == ALBUM_IMAGE_PREFIX + "Singer/Record"
    # the track shows the image of its album
    assert not track.metadata.images


def test_an_untagged_song_is_named_after_its_file() -> None:
    """A song without tags gets the name of its file, no album and an image of its own."""
    track = PARSER.track({"file": "Other/My Song.mp3", "format": "44100:f:2"})

    assert track.name == "My Song"
    assert track.album is None
    assert track.image is not None
    assert track.image.path == "Other/My Song.mp3"
    assert next(iter(track.provider_mappings)).audio_format.bit_depth == 32


def test_artists_in_several_tag_values_stay_apart() -> None:
    """An artist tag MPD reports with several values gives one artist per value."""
    track = PARSER.track({"file": "a.flac", "artist": ["One & Two", "Three"], "album": "X"})

    assert [artist.name for artist in track.artists] == ["One & Two", "Three"]
    # without an album artist the album goes by the first artist
    assert album_id({"file": "a.flac", "artist": ["One & Two", "Three"], "album": "X"}) == (
        "One%20%26%20Two/X"
    )


def test_a_guest_does_not_split_an_album_without_album_artist() -> None:
    """Without an album artist, songs of an album with and without a guest share its id."""
    solo = album_id({"file": "1.flac", "artist": "Singer", "album": "Duets"})
    with_guest = album_id({"file": "2.flac", "artist": "Singer feat. Guest", "album": "Duets"})

    assert solo == with_guest == "Singer/Duets"
    track = PARSER.track({"file": "2.flac", "artist": "Singer feat. Guest", "album": "Duets"})
    assert isinstance(track.album, Album)
    assert track.album.item_id == solo
    assert [artist.name for artist in track.album.artists] == ["Singer"]


@pytest.mark.parametrize(
    ("artist", "album"),
    [("AC/DC", "Back/In Black"), ("", "No artist"), ('Q"uote', "50% off")],
)
def test_an_album_id_gives_back_artist_and_album(artist: str, album: str) -> None:
    """
    An album id splits into the artist and album it was made of, also with slashes in them.

    :param artist: The album artist.
    :param album: The album name.
    """
    prov_album_id = album_id({"file": "x.flac", "albumartist": artist, "album": album})

    assert prov_album_id is not None
    assert split_album_id(prov_album_id) == (artist, album)


def test_an_invalid_album_id_is_not_found() -> None:
    """An id that is no album id of the provider is reported as not found."""
    with pytest.raises(MediaNotFoundError):
        split_album_id("no separator")


def test_a_stream_url_of_a_playlist_becomes_a_track() -> None:
    """A URL in a stored playlist is a track named by the title MPD has for it."""
    track = PARSER.track({"file": "http://radio.example/stream", "title": "Radio"})

    assert (track.item_id, track.name, track.album) == (
        "http://radio.example/stream",
        "Radio",
        None,
    )
