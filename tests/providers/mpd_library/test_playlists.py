"""Tests for the stored playlists of a real MPD."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError

from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant.providers.mpd_library.provider import MPDLibraryProvider

    from .conftest import MPDServer

FIRST = "Art'ist/Al bum/01.flac"
SECOND = "Art'ist/Al bum/02.flac"
RADIO = "http://radio.example/live"


async def _uris(provider: MPDLibraryProvider, name: str) -> list[str]:
    """
    Return the uris of the tracks of a playlist, checking their positions.

    :param provider: The provider.
    :param name: The name of the playlist.
    """
    tracks = await provider.get_playlist_tracks(name)
    assert [track.position for track in tracks] == list(range(1, len(tracks) + 1))
    return [track.item_id for track in tracks]


async def test_a_stored_playlist_lists_songs_and_stream_urls(
    provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """A stored playlist lists its songs and stream URLs in order, and is editable."""
    for uri in (SECOND, RADIO, FIRST):
        await mpd_server.command("playlistadd", "Mix", uri)

    playlists = [playlist async for playlist in provider.get_library_playlists()]
    tracks = await provider.get_playlist_tracks("Mix")

    assert [(playlist.item_id, playlist.is_editable) for playlist in playlists] == [("Mix", True)]
    assert (await provider.get_playlist("Mix")).name == "Mix"
    assert [track.item_id for track in tracks] == [SECOND, RADIO, FIRST]
    assert tracks[0].position == 1
    assert tracks[0].name == "Second"
    assert await provider.get_playlist_tracks("Mix", page=1) == []
    with pytest.raises(MediaNotFoundError):
        await provider.get_playlist("Missing")
    with pytest.raises(MediaNotFoundError):
        await provider.get_playlist_tracks("Missing")


async def test_file_urls_in_a_playlist_are_left_out(
    provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """A file:// URL in a stored playlist is not listed, so it can not be played."""
    playlist_file = mpd_server.music_directory.parent / "playlists" / "Local.m3u"
    playlist_file.write_text(f"{FIRST}\nfile:///etc/passwd\n{RADIO}\n")

    tracks = await provider.get_playlist_tracks("Local")

    assert [(track.item_id, track.position) for track in tracks] == [(FIRST, 1), (RADIO, 3)]


async def test_a_playlist_is_created_and_edited(provider: MPDLibraryProvider) -> None:
    """A new playlist starts empty; tracks are added, moved and removed by position."""
    playlist = await provider.create_playlist("New", {MediaType.TRACK})
    assert playlist.item_id == "New"
    assert await _uris(provider, "New") == []
    with pytest.raises(InvalidDataError):
        await provider.create_playlist("New", {MediaType.TRACK})

    await provider.add_playlist_tracks("New", [FIRST, SECOND, RADIO])
    await provider.move_playlist_track("New", 3, 1)
    assert await _uris(provider, "New") == [RADIO, FIRST, SECOND]

    await provider.remove_playlist_tracks("New", (1, 3))
    assert await _uris(provider, "New") == [FIRST]
    with pytest.raises(InvalidDataError):
        await provider.move_playlist_track("New", 1, 5)


async def test_block_moves_use_single_moves(provider: MPDLibraryProvider) -> None:
    """Moving several tracks at once keeps their order, through the single moves of MPD."""
    await provider.create_playlist("Block", {MediaType.TRACK})
    await provider.add_playlist_tracks("Block", [FIRST, SECOND, RADIO])

    await MusicProvider.move_playlist_tracks(provider, "Block", [2, 3], 1)

    assert await _uris(provider, "Block") == [SECOND, RADIO, FIRST]
    assert ProviderFeature.PLAYLIST_TRACKS_MOVE in provider.supported_features
