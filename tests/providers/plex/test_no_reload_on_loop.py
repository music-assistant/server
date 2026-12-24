"""Tests that parsing Plex items never makes plexapi reload them on the event loop."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from xml.etree import ElementTree as ET

import plexapi.exceptions
from plexapi.audio import Artist as PlexArtist
from plexapi.playlist import Playlist as PlexPlaylist

from music_assistant.providers.plex import PlexProvider
from tests.providers.plex.test_full_metadata import _FakePlexItem, _make_provider


def _partial_artist(server: MagicMock) -> PlexArtist:
    """Build an artist as a library listing returns it: without summary or genres."""
    data = ET.Element(
        "Directory",
        {"ratingKey": "7", "key": "/library/metadata/7/children", "type": "artist", "title": "A"},
    )
    return PlexArtist(server, data, initpath="/library/sections/1/all")


def _partial_playlist(server: MagicMock, rating_key: int) -> PlexPlaylist:
    """Build a playlist as the playlists listing returns it."""
    data = ET.Element(
        "Playlist",
        {
            "ratingKey": str(rating_key),
            "key": f"/playlists/{rating_key}/items",
            "type": "playlist",
            "title": f"Playlist {rating_key}",
            "summary": "",
            "smart": "0",
        },
    )
    return PlexPlaylist(server, data, initpath="/playlists")


async def test_parser_sends_no_request_for_a_partial_object() -> None:
    """A parser reads only what it was given: an attribute a listing lacked sends nothing."""
    server = MagicMock()
    artist = _partial_artist(server)
    assert artist.isPartialObject()
    provider: Any = MagicMock()
    provider.instance_id = "plex_instance_1"
    provider._baseurl = "http://plex.local:32400"
    provider._run_async = AsyncMock()

    parsed = await PlexProvider._parse_artist(provider, artist)

    assert parsed.name == "A"
    assert parsed.metadata.description is None
    server.query.assert_not_called()
    provider._run_async.assert_not_awaited()


async def test_library_playlists_send_no_request_per_playlist() -> None:
    """Playlists are parsed from the listing, with no request (or token check) per playlist."""
    server = MagicMock()
    playlists = [_partial_playlist(server, key) for key in (1, 2, 3)]
    provider = _make_provider([])
    provider._baseurl = "http://plex.local:32400"
    provider._plex_library.playlists = MagicMock(return_value=playlists)
    provider.get_myplex_account_and_refresh_token = AsyncMock()

    parsed = [playlist async for playlist in provider.get_library_playlists()]

    assert [playlist.name for playlist in parsed] == ["Playlist 1", "Playlist 2", "Playlist 3"]
    server.query.assert_not_called()
    # the listing itself is the only call
    assert provider.get_myplex_account_and_refresh_token.await_count == 1


async def test_items_the_batch_did_not_return_are_loaded_together() -> None:
    """Items the batched request left out are loaded in the caller, in one thread call."""
    server = MagicMock()
    artists = [_partial_artist(server), _partial_artist(server)]
    for artist in artists:
        artist.reload = MagicMock()
    provider = _make_provider([])
    provider._plex_library.fetchItems = MagicMock(side_effect=plexapi.exceptions.NotFound("404"))
    provider._run_async = AsyncMock(side_effect=lambda call, *args, **kwargs: call(*args, **kwargs))

    items = [item async for item in provider._load_full_metadata(artists)]

    assert items == artists
    # one call for the batch, one for every item it left out
    assert provider._run_async.await_count == 2
    for artist in artists:
        artist.reload.assert_called_once_with()
        # and the parsers can not reload it on the event loop afterwards
        assert artist._autoReload is False


async def test_album_tracks_are_loaded_in_one_request() -> None:
    """An album's tracks are loaded in full with one request, not one per track."""
    listing = [_FakePlexItem(1), _FakePlexItem(2), _FakePlexItem(3)]
    provider = _make_provider(listing)
    album = MagicMock()
    album.tracks = MagicMock(return_value=listing)
    provider._get_data = AsyncMock(return_value=album)

    tracks = await provider.get_album_tracks.__wrapped__(provider, "/library/metadata/9")

    assert provider._plex_library.fetchItems.call_count == 1
    assert all(track.full for track in tracks)


async def test_search_results_are_loaded_in_one_request() -> None:
    """Search results are loaded in full with one request before they are parsed."""
    listing = [_FakePlexItem(1), _FakePlexItem(2)]
    provider = _make_provider(listing)
    provider._search_artist = AsyncMock(return_value=listing)

    results = await provider._search_and_parse(
        provider._search_artist("query", 5), provider._parse_artist
    )

    assert provider._plex_library.fetchItems.call_count == 1
    assert [item.ratingKey for item in results] == [1, 2]
    assert all(item.full for item in results)


async def test_items_plex_does_not_know_are_kept() -> None:
    """When Plex knows none of the keys (a 404), the items are kept as they are."""
    listing = [_FakePlexItem(1), _FakePlexItem(2)]
    provider = _make_provider(listing)
    provider._plex_library.fetchItems = MagicMock(side_effect=plexapi.exceptions.NotFound("404"))

    items = [item async for item in provider._load_full_metadata(listing)]

    assert items == listing


async def test_items_without_rating_key_are_kept() -> None:
    """A hub entry without a rating key is passed on, and only the others are fetched."""
    entry = MagicMock(spec=["type", "title"])
    item = _FakePlexItem(1)
    provider = _make_provider([item])

    items = [loaded async for loaded in provider._load_full_metadata([item, entry])]

    assert items[0].full
    assert items[1] is entry
    assert provider._plex_library.fetchItems.call_args.args[0] == [1]
