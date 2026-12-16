"""Tests that parsing Plex items never makes plexapi reload them on the event loop."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from xml.etree import ElementTree as ET

import plexapi.exceptions
from plexapi.audio import Artist as PlexArtist

from music_assistant.providers.plex import PlexProvider
from tests.providers.plex.test_full_metadata import _FakePlexItem, _make_provider


def _partial_artist(server: MagicMock) -> PlexArtist:
    """Build an artist as a library listing returns it: without summary or genres."""
    data = ET.Element(
        "Directory",
        {"ratingKey": "7", "key": "/library/metadata/7/children", "type": "artist", "title": "A"},
    )
    return PlexArtist(server, data, initpath="/library/sections/1/all")


async def test_partial_object_is_loaded_off_the_loop() -> None:
    """A partial object is reloaded in a thread, and reading it afterwards sends nothing."""
    server = MagicMock()
    artist = _partial_artist(server)
    assert artist.isPartialObject()
    provider: Any = MagicMock()
    provider._run_async = AsyncMock()

    loaded = await PlexProvider._ensure_loaded(provider, artist)

    provider._run_async.assert_awaited_once_with(artist.reload)
    server.query.assert_not_called()
    # an attribute the listing lacked no longer makes plexapi reload the item
    assert loaded.summary is None
    server.query.assert_not_called()


async def test_loaded_object_is_not_reloaded() -> None:
    """An object already loaded in full (as library sync does) is not fetched again."""
    artist = _partial_artist(MagicMock())
    artist._autoReload = False
    provider: Any = MagicMock()
    provider._run_async = AsyncMock()

    await PlexProvider._ensure_loaded(provider, artist)

    provider._run_async.assert_not_awaited()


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
    """When Plex knows none of the keys (a 404), the items are kept for the parsers to load."""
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
