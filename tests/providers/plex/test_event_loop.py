"""Tests that the Plex provider sends no request to the server on the event loop."""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from xml.etree import ElementTree as ET

import plexapi
import pytest
import requests
from music_assistant_models.enums import MediaType, StreamType
from plexapi.library import MusicSection

from music_assistant.providers.plex import setup
from music_assistant.providers.plex.constants import (
    CONF_IMPORT_COLLECTIONS,
    CONF_PLEX_FAVORITE_THRESHOLD,
    CONF_PLEX_UNLIKE_RATING,
    STREAM_QUALITY_128,
)

if TYPE_CHECKING:
    from collections.abc import Callable

ARTIST = "/library/metadata/1"
ALBUM = "/library/metadata/2"
TRACK = "/library/metadata/3"
SINGLE_TRACK_ALBUM = "/library/metadata/22"
PLAYLIST = "/playlists/4"
COLLECTION = "/library/metadata/5"

# the last digit of a rating key says what kind of item it is
KINDS = {1: "artist", 2: "album", 3: "track", 4: "playlist", 5: "collection"}
LISTED = {
    "artist": [1, 11],
    "album": [2, 12],
    "track": [3, 13],
    "playlist": [4, 14],
    "collection": [5, 15],
}
CHILDREN = {1: [2, 12], 2: [3, 13], 5: [3, 13], 22: [3]}
RATED_KEY = 13


def _element(rating_key: int, *, full: bool) -> ET.Element:
    """
    Build an item as Plex returns it, with only the attributes it always has.

    :param rating_key: Rating key of the item.
    :param full: Whether to add the details that a listing leaves out.
    """
    kind = KINDS[rating_key % 10]
    attrs = {
        "ratingKey": str(rating_key),
        "key": f"/library/metadata/{rating_key}",
        "type": kind,
        "title": f"{kind} {rating_key}",
        "librarySectionID": "1",
    }
    if kind == "playlist":
        attrs |= {"key": f"/playlists/{rating_key}/items", "smart": "0"}
    elif kind == "album":
        attrs |= {"parentKey": ARTIST, "parentTitle": "artist 1"}
    elif kind == "track":
        attrs |= {
            "parentKey": ALBUM,
            "parentTitle": "album 2",
            "grandparentKey": ARTIST,
            "grandparentTitle": "artist 1",
        }
    if rating_key == RATED_KEY:
        attrs["userRating"] = "10.0"
    element = ET.Element({"track": "Track", "playlist": "Playlist"}.get(kind, "Directory"), attrs)
    if kind == "track":
        media = ET.SubElement(element, "Media", {"container": "mp4"})
        part = ET.SubElement(media, "Part", {"id": "1", "key": "/part", "size": "10"})
        if full:
            ET.SubElement(part, "Stream", {"id": "1", "streamType": "2"})
    if full:
        ET.SubElement(element, "Genre", {"tag": "Rock"})
    return element


class _FakePlexServer:
    """Plex server stand-in that records the requests sent on the thread it was created on."""

    _baseurl = "http://plex.local:32400"
    _token = "token"
    machineIdentifier = "machine"  # noqa: N815

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.requests_on_loop: list[str] = []
        self.library = MagicMock()
        self._loop_thread = threading.get_ident()

    def url(self, key: str, includeToken: bool | None = None) -> str:  # noqa: N803
        return f"{self._baseurl}{key}"

    def _buildWebURL(self, **_kwargs: Any) -> str:  # noqa: N802
        return "http://plex.local/web"

    def query(self, key: str, **_kwargs: Any) -> ET.Element:
        self.requests.append(key)
        if threading.get_ident() == self._loop_thread:
            self.requests_on_loop.append(key)
        path = key.split("?", maxsplit=1)[0]
        root = ET.Element("MediaContainer", {"librarySectionID": "1", "totalSize": "2"})
        if path.startswith("/hubs"):
            for kind, rating_keys in LISTED.items():
                hub = ET.SubElement(root, "Hub", {"hubIdentifier": kind, "title": kind})
                hub.extend(_element(rating_key, full=False) for rating_key in rating_keys)
            # Plex lists a radio station as a playlist without a rating key
            hub = ET.SubElement(root, "Hub", {"hubIdentifier": "station", "title": "station"})
            station = {"key": "/stations/1", "type": "playlist", "title": "Library Radio"}
            ET.SubElement(hub, "Playlist", station)
            return root
        full = False
        if path.startswith("/list/"):
            rating_keys = LISTED[path.removeprefix("/list/")]
        elif path.endswith(("/items", "/nearest")):
            rating_keys = LISTED["track"]
        elif match := re.fullmatch(r"/library/metadata/(\d+)/children", path):
            rating_keys = CHILDREN[int(match[1])]
        else:
            full = True
            rating_keys = [int(rating_key) for rating_key in path.split("/")[-1].split(",")]
        root.extend(_element(rating_key, full=full) for rating_key in rating_keys)
        return root


@pytest.fixture(name="make_provider")
def make_provider_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Any]:
    """Return a coroutine function that sets up the provider on a fake Plex server."""
    # the provider changes this process-wide setting
    monkeypatch.setattr(plexapi.CONFIG, "data", dict(plexapi.CONFIG.data))

    async def make_provider(library_type: str = "music", **config: Any) -> Any:
        mass = MagicMock()
        mass.server_id = "server_id"
        mass.config.get = lambda key, default=None: (
            {"library_type": library_type, "token": "local_auth"}
            if str(key).endswith("/setup_data")
            else default
        )
        mass.config.get_raw_provider_config_value = lambda _instance_id, _key: None
        mass.config.decrypt_string = lambda value: value
        mass.music.artists.get_library_items_by_query = AsyncMock(return_value=[])
        values = {
            "log_level": "INFO",
            CONF_IMPORT_COLLECTIONS: True,
            CONF_PLEX_FAVORITE_THRESHOLD: 8.0,
            CONF_PLEX_UNLIKE_RATING: 2.0,
            **config,
        }
        provider_config = MagicMock(instance_id="plex_instance_1")
        provider_config.get_value = lambda key, default=None: values.get(key, default)
        manifest = MagicMock(type="music", domain="plex")
        provider: Any = await setup(mass, manifest, provider_config)

        server: Any = _FakePlexServer()
        section_data = ET.Element("Directory", {"key": "1", "type": "artist", "title": "Music"})
        library: Any = MusicSection(server, section_data, initpath="/library/sections")
        server.library.sectionByID.return_value = library

        def lister(kind: str) -> Callable[..., Any]:
            return lambda **kwargs: (
                [] if kwargs.get("container_start") else library.fetchItems(f"/list/{kind}")
            )

        for method, kind in {
            "all": "artist",
            "albums": "album",
            "playlists": "playlist",
            "collections": "collection",
            "searchArtists": "artist",
            "searchAlbums": "album",
            "searchTracks": "track",
        }.items():
            setattr(library, method, lister(kind))
        library.search = lambda libtype, **_kwargs: lister(libtype)()
        provider._plex_server = server
        provider._plex_library = library
        provider._baseurl = server._baseurl
        provider._myplex_account = MagicMock()
        return provider

    return make_provider


async def _call(provider: Any, method: str, *args: Any) -> Any:
    """Call a provider method past its cache, reading a listing to its end."""
    function = getattr(type(provider), method)
    result = getattr(function, "__wrapped__", function)(provider, *args)
    if hasattr(result, "__aiter__"):
        return [item async for item in result]
    return await result


@pytest.mark.parametrize(
    ("library_type", "method", "args"),
    [
        ("music", "search", ("query", list(MediaType))),
        ("music", "get_library_artists", ()),
        ("music", "get_library_albums", ()),
        ("music", "get_library_tracks", ()),
        ("music", "get_library_playlists", ()),
        ("music", "get_artist", (ARTIST,)),
        ("music", "get_album", (ALBUM,)),
        ("music", "get_track", (TRACK,)),
        ("music", "get_playlist", (PLAYLIST,)),
        ("music", "get_playlist", (f"collection:{COLLECTION}",)),
        ("music", "get_album_tracks", (ALBUM,)),
        ("music", "get_playlist_tracks", (PLAYLIST,)),
        ("music", "get_playlist_tracks", (f"collection:{COLLECTION}",)),
        ("music", "get_artist_albums", (ARTIST,)),
        ("music", "get_artist_toptracks", (ARTIST,)),
        ("music", "get_similar_tracks", (TRACK,)),
        ("music", "_fetch_recommendation_payload", ()),
        ("music", "get_stream_details", (TRACK, MediaType.TRACK)),
        ("audiobooks", "get_library_audiobooks", ()),
        ("audiobooks", "get_audiobook", (f"audiobook:{ALBUM}",)),
        ("audiobooks", "get_stream_details", (f"audiobook:{ALBUM}", MediaType.AUDIOBOOK)),
        ("audiobooks", "get_resume_position", (f"audiobook:{ALBUM}", MediaType.AUDIOBOOK)),
        ("podcasts", "get_library_podcasts", ()),
        ("podcasts", "get_podcast", (f"podcast:{ALBUM}",)),
        ("podcasts", "get_podcast_episodes", (f"podcast:{ALBUM}",)),
        ("podcasts", "get_podcast_episode", (f"podcast_episode:{TRACK}",)),
        (
            "podcasts",
            "get_stream_details",
            (f"podcast_episode:{TRACK}", MediaType.PODCAST_EPISODE),
        ),
        (
            "podcasts",
            "get_resume_position",
            (f"podcast_episode:{TRACK}", MediaType.PODCAST_EPISODE),
        ),
    ],
)
async def test_no_request_on_the_event_loop(
    make_provider: Callable[..., Any], library_type: str, method: str, args: tuple[Any, ...]
) -> None:
    """Reading an attribute that Plex left out of its answer does not hold the event loop."""
    provider = await make_provider(library_type)

    assert await _call(provider, method, *args)

    assert provider._plex_server.requests
    assert provider._plex_server.requests_on_loop == []


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("get_album_tracks", (ALBUM,)),
        ("get_playlist_tracks", (f"collection:{COLLECTION}",)),
        ("get_artist_albums", (ARTIST,)),
        ("get_artist_toptracks", (ARTIST,)),
        ("get_similar_tracks", (TRACK,)),
    ],
)
async def test_listed_items_have_their_details(
    make_provider: Callable[..., Any], method: str, args: tuple[Any, ...]
) -> None:
    """A list has the details of every item, from one request for all of them."""
    provider = await make_provider()

    items = await _call(provider, method, *args)

    assert [item.metadata.genres for item in items] == [{"Rock"}, {"Rock"}]
    detail_requests = [key for key in provider._plex_server.requests if "," in key]
    assert len(detail_requests) == 1


async def test_search_results_have_their_details(make_provider: Callable[..., Any]) -> None:
    """Search results have the details and the favorite state of the item in Plex."""
    provider = await make_provider()

    media_types = [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK]
    results = await _call(provider, "search", "query", media_types)

    for items in (results.artists, results.albums, results.tracks):
        assert [item.metadata.genres for item in items] == [{"Rock"}, {"Rock"}]
    assert [track.favorite for track in results.tracks] == [None, True]


async def test_recommendations_keep_items_without_details(
    make_provider: Callable[..., Any],
) -> None:
    """A recommendation row keeps its playlists and stations, which have no details to load."""
    provider = await make_provider()

    folders = {folder.name: folder for folder in await provider._fetch_recommendation_payload()}

    assert [item.name for item in folders["playlist"].items] == ["playlist 4", "playlist 14"]
    assert [item.name for item in folders["station"].items] == ["Library Radio"]
    assert [item.metadata.genres for item in folders["album"].items] == [{"Rock"}, {"Rock"}]


async def test_recommendation_row_without_loaded_details_is_kept(
    make_provider: Callable[..., Any],
) -> None:
    """A row whose details can not be loaded shows its items as listed, next to the other rows."""
    provider = await make_provider()
    query = provider._plex_server.query

    def failing_query(key: str, **kwargs: Any) -> ET.Element:
        if key.startswith("/library/metadata/2,12"):
            raise requests.exceptions.ReadTimeout
        element: ET.Element = query(key, **kwargs)
        return element

    provider._plex_server.query = failing_query

    folders = {folder.name: folder for folder in await provider._fetch_recommendation_payload()}

    assert [item.name for item in folders["album"].items] == ["album 2", "album 12"]
    assert [item.metadata.genres for item in folders["artist"].items] == [{"Rock"}, {"Rock"}]


async def test_single_file_audiobook_is_transcoded(make_provider: Callable[..., Any]) -> None:
    """An audiobook of one file is transcoded when the user chose a lower quality."""
    provider = await make_provider("audiobooks", stream_quality=STREAM_QUALITY_128)

    details = await provider.get_stream_details(
        f"audiobook:{SINGLE_TRACK_ALBUM}", MediaType.AUDIOBOOK
    )

    assert details.stream_type == StreamType.HLS
    assert provider._plex_server.requests_on_loop == []
