"""Tests for looking up, browsing, searching and streaming the library of a real MPD."""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from music_assistant_models.enums import MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Album, BrowseFolder, Track

from music_assistant.providers.mpd_library.constants import (
    ACCESS_HTTP,
    CONF_AUDIO_ACCESS,
    CONF_HOST,
    CONF_HTTP_BASE_URL,
)
from music_assistant.providers.mpd_library.parsers import ALBUM_IMAGE_PREFIX

from .conftest import MBID_ALBUM, _ffmpeg, add_provider

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.mpd_library.provider import MPDLibraryProvider

    from .conftest import MPDServer

ALBUM_ID = "Art%27ist/Al%20bum"
WEIRD = 'We"ird\\Name/x y.mp3'


async def test_a_track_is_looked_up_by_its_uri(provider: MPDLibraryProvider) -> None:
    """A track is found by its uri, with the album and artists its tags give."""
    track = await provider.get_track("Art'ist/Al bum/02.flac")

    assert track.name == "Second"
    assert [artist.name for artist in track.artists] == ["Art'ist", "Guest"]
    assert isinstance(track.album, Album)
    assert track.album.item_id == ALBUM_ID

    with pytest.raises(MediaNotFoundError):
        await provider.get_track("Missing/song.flac")


async def test_an_album_and_its_tracks_are_looked_up(provider: MPDLibraryProvider) -> None:
    """An album is found by its id, and lists its tracks in album order."""
    album = await provider.get_album(ALBUM_ID)
    tracks = await provider.get_album_tracks(ALBUM_ID)

    assert (album.name, album.year, album.mbid) == ("Al bum", 2001, MBID_ALBUM)
    assert [track.item_id for track in tracks] == [
        "Art'ist/Al bum/01.flac",
        "Art'ist/Al bum/02.flac",
    ]
    with pytest.raises(MediaNotFoundError):
        await provider.get_album("Art'ist/Nothing")


async def test_an_artist_is_found_also_as_a_guest(provider: MPDLibraryProvider) -> None:
    """An artist named only next to another one in a tag is found, with the album it is on."""
    guest = await provider.get_artist("Guest")
    albums = await provider.get_artist_albums("Guest")

    assert guest.name == "Guest"
    assert [album.item_id for album in albums] == [ALBUM_ID]
    assert await provider.get_artist('Back\\slash "Quote"')
    with pytest.raises(MediaNotFoundError):
        await provider.get_artist("Nobody")


async def test_a_song_streams_from_the_music_directory(
    provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """A song streams as a local file below the music directory, which ffmpeg can decode."""
    details = await provider.get_stream_details(WEIRD, MediaType.TRACK)

    assert details.stream_type == StreamType.LOCAL_FILE
    assert details.path == str(mpd_server.music_directory / WEIRD)
    assert details.can_seek
    fd = await provider.open_local_file(str(details.path))
    assert fd is not None
    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-i", f"pipe:{fd}", "-f", "null", "-",
            pass_fds=(fd,),
        )  # fmt: skip
        assert await process.wait() == 0
    finally:
        os.close(fd)


async def test_a_file_outside_the_music_directory_is_refused(
    provider: MPDLibraryProvider, mpd_server: MPDServer, tmp_path: Path
) -> None:
    """A link in the music directory that leads out of it is not opened."""
    outside = tmp_path / "secret.mp3"
    outside.write_bytes(b"not for you")
    (mpd_server.music_directory / "escape.mp3").symlink_to(outside)

    with pytest.raises(MediaNotFoundError) as exc_info:
        await provider.open_local_file(str(mpd_server.music_directory / "escape.mp3"))
    assert exc_info.value.translation_key == "path_outside_folder"
    assert exc_info.value.translation_owner is None


async def test_a_file_url_is_never_streamed(provider: MPDLibraryProvider) -> None:
    """A file:// URL is no stream: it is looked up as a song of the database, and not found."""
    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details("file:///etc/passwd", MediaType.TRACK)
    with pytest.raises(MediaNotFoundError):
        await provider.get_track("file:///etc/passwd")


async def test_an_artist_is_found_behind_many_longer_names(
    provider: MPDLibraryProvider, mpd_server: MPDServer, tmp_path: Path
) -> None:
    """An artist without album artist tags is found even when many longer names contain it."""
    # ordered before "Air/", so the search lists all of them first
    decoy = tmp_path / "decoy.mp3"
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=1", "-metadata", "artist=Air Supply", str(decoy))
    for index in range(12):
        target = mpd_server.music_directory / f"A{index:02}/song.mp3"
        target.parent.mkdir()
        shutil.copy(decoy, target)
    target = mpd_server.music_directory / "Air/song.mp3"
    target.parent.mkdir()
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=1", "-metadata", "artist=Air", str(target))
    await mpd_server.update()

    with patch("music_assistant.providers.mpd_library.provider.SYNC_PAGE_SIZE", 5):
        artist = await provider.get_artist("Air")

    assert artist.name == "Air"


async def test_an_artist_named_only_in_a_shared_album_artist_tag_is_found(
    provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """An artist found in an album artist tag naming two ("A; B") is found with its album."""
    target = mpd_server.music_directory / "Shared/song.mp3"
    target.parent.mkdir()
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=duration=1",
        "-metadata",
        "artist=Lead",
        "-metadata",
        "album_artist=Lead; Visitor",
        "-metadata",
        "album=Shared",
        str(target),
    )
    await mpd_server.update()

    artist = await provider.get_artist("Visitor")
    albums = await provider.get_artist_albums("Visitor")

    assert artist.name == "Visitor"
    assert [album.name for album in albums] == ["Shared"]


async def test_a_song_streams_from_the_base_url(
    e2e_mass: MusicAssistant, mpd_server: MPDServer
) -> None:
    """With HTTP access, a song streams from below the base URL, its uri percent-encoded."""
    prov = await add_provider(
        e2e_mass,
        {
            CONF_HOST: "127.0.0.1",
            "port": mpd_server.port,
            CONF_AUDIO_ACCESS: ACCESS_HTTP,
            CONF_HTTP_BASE_URL: "http://nas.example/music/",
        },
    )

    details = await prov.get_stream_details(WEIRD, MediaType.TRACK)

    assert details.stream_type == StreamType.HTTP
    assert details.path == "http://nas.example/music/We%22ird%5CName/x%20y.mp3"


async def test_a_stream_url_streams_as_is(provider: MPDLibraryProvider) -> None:
    """A stream URL of a stored playlist is streamed from that URL, without seeking."""
    details = await provider.get_stream_details("http://radio.example/live", MediaType.TRACK)

    assert (details.stream_type, details.path, details.can_seek) == (
        StreamType.HTTP,
        "http://radio.example/live",
        False,
    )


async def test_pictures_come_from_mpd(provider: MPDLibraryProvider, mpd_server: MPDServer) -> None:
    """An album shows the cover file of its folder, a song its embedded picture, else none."""
    cover = (mpd_server.music_directory / "Art'ist/Al bum/cover.jpg").read_bytes()

    assert await provider.resolve_image(ALBUM_IMAGE_PREFIX + ALBUM_ID) == cover
    embedded = await provider.resolve_image("Pictures/embedded.mp3")
    assert isinstance(embedded, bytes)
    assert embedded.startswith(b"\xff\xd8")
    assert await provider.resolve_image("Other/untagged.mp3") is None
    assert await provider.resolve_image(ALBUM_IMAGE_PREFIX + "Nobody/Nothing") is None


async def test_folders_of_the_music_directory_are_browsed(provider: MPDLibraryProvider) -> None:
    """The root offers the folders next to the library, and a folder lists folders and songs."""
    root = await provider.browse(f"{provider.instance_id}://")
    folders = await provider.browse(f"{provider.instance_id}://folders")
    album_folder = await provider.browse(f"{provider.instance_id}://folders/Art'ist/Al bum")

    assert [item.item_id for item in root][:1] == ["folders"]
    assert {item.name for item in folders if isinstance(item, BrowseFolder)} == {
        "Art'ist",
        'We"ird\\Name',
        "Pictures",
        "Other",
    }
    assert [item.item_id for item in album_folder if isinstance(item, Track)] == [
        "Art'ist/Al bum/01.flac",
        "Art'ist/Al bum/02.flac",
    ]
    with pytest.raises(MediaNotFoundError):
        await provider.browse(f"{provider.instance_id}://folders/Missing")


async def test_search_finds_tracks_albums_and_artists(provider: MPDLibraryProvider) -> None:
    """A search ignores case and finds tracks, albums and artists."""
    result = await provider.search(
        "SECOND", [MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST], limit=5
    )
    by_album = await provider.search("al BUM", [MediaType.ALBUM], limit=5)
    by_artist = await provider.search("guest", [MediaType.ARTIST], limit=5)

    assert [track.item_id for track in result.tracks] == ["Art'ist/Al bum/02.flac"]
    assert not result.albums
    assert [album.item_id for album in by_album.albums] == [ALBUM_ID]
    assert [artist.name for artist in by_artist.artists] == ["Guest"]
