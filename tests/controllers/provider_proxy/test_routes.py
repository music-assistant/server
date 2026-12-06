"""The routing table and the rewrite of a provider request to the proxy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from multidict import CIMultiDict
from yarl import URL

from music_assistant.constants import MASS_USER_AGENT
from music_assistant.controllers.provider_proxy.routes import (
    ROUTES,
    Route,
    match_route,
    on_shared_app,
    proxied_headers,
    proxied_url,
)
from music_assistant.providers.lrclib import DEFAULT_API_URL as LRCLIB_API_URL
from music_assistant.providers.spotify.session import API_URL as SPOTIFY_API_URL

if TYPE_CHECKING:
    from aiohttp import ClientHandlerType, ClientRequest, ClientResponse

ROUTE = Route(
    key="demo",
    hosts=frozenset({"api.example.org"}),
    path_prefixes=("/v2/",),
    app_key_params=frozenset({"api_key"}),
)

# the lookups as the LRCLIB and fanart.tv providers send them
LYRICS_QUERY = {
    "track_name": "Get Lucky",
    "artist_name": "Daft Punk",
    "album_name": "Random Access Memories",
    "duration": 369,
}
FANART_URL = "https://webservice.fanart.tv/v3/music"
ARTIST_MBID = "056e4f3e-d505-4dad-8ec1-d04f521cbb56"
RELEASE_GROUP_MBID = "aa997ea0-2936-40bd-884d-3af8a0e064dc"
# a Spotify request as the provider sends it, with the user's login
SPOTIFY_LOGIN = {"Authorization": "Bearer user-token"}
SPOTIFY_PARAMS = {"market": "NL", "country": "NL"}


class _Matched(Exception):
    """Ends a request once the routing table has seen it, before it connects."""

    def __init__(self, route: Route | None) -> None:
        """Initialize with the route the request matched."""
        super().__init__()
        self.route = route


def test_table_names_explicit_paths() -> None:
    """No route sends a whole host through the proxy: audio may live on the same host."""
    for route in ROUTES:
        assert route.path_prefixes
        assert all(prefix.startswith("/") and prefix != "/" for prefix in route.path_prefixes)


async def test_lrclib_lookup_is_routed() -> None:
    """A lyrics lookup at LRCLIB's own address goes through the proxy."""
    route = await _route_of(
        f"{LRCLIB_API_URL}/get", params=LYRICS_QUERY, headers={"User-Agent": MASS_USER_AGENT}
    )
    assert route is not None
    assert route.key == "lrclib"


async def test_custom_lrclib_address_stays_direct() -> None:
    """A lyrics lookup at a custom LRCLIB address stays direct."""
    assert await _route_of("https://lyrics.example.org/api/get", params=LYRICS_QUERY) is None


@pytest.mark.parametrize("path", [ARTIST_MBID, f"albums/{RELEASE_GROUP_MBID}"])
async def test_fanarttv_lookup_is_routed(path: str) -> None:
    """An artist or album artwork lookup with the app's key goes through the proxy."""
    route = await _route_of(f"{FANART_URL}/{path}", headers={"api-key": "app-key"})
    assert route is not None
    assert route.key == "fanarttv"


async def test_fanarttv_lookup_with_personal_key_stays_direct() -> None:
    """An artwork lookup with the user's personal key stays direct."""
    headers = {"api-key": "app-key", "client_key": "personal-key"}
    assert await _route_of(f"{FANART_URL}/{ARTIST_MBID}", headers=headers) is None


@pytest.mark.parametrize(
    "endpoint",
    [
        "search?q=daft+punk&type=artist,album",
        "artists/4tZwfgrHOc3mvqYlEYSvVi",
        "artists/4tZwfgrHOc3mvqYlEYSvVi/albums?include_groups=album,single,compilation",
        "artists/4tZwfgrHOc3mvqYlEYSvVi/top-tracks",
        "albums/4m2880jivSbbyEGAKfITCa",
        "albums/4m2880jivSbbyEGAKfITCa/tracks",
        "tracks/69kOkLUCkxIZYexIgSG8rq",
    ],
)
async def test_spotify_catalog_request_of_the_shared_app_is_routed(endpoint: str) -> None:
    """A catalog request made on MA's own Spotify app goes through the proxy."""
    with on_shared_app():
        route = await _route_of(
            f"{SPOTIFY_API_URL}/{endpoint}", params=SPOTIFY_PARAMS, headers=SPOTIFY_LOGIN
        )
    assert route is not None
    assert route.key == "spotify"


async def test_spotify_request_of_a_custom_client_id_stays_direct() -> None:
    """A catalog request on another app, such as a custom Client ID, stays direct."""
    url = f"{SPOTIFY_API_URL}/tracks/69kOkLUCkxIZYexIgSG8rq"
    with on_shared_app(False):
        assert await _route_of(url, params=SPOTIFY_PARAMS, headers=SPOTIFY_LOGIN) is None
    assert await _route_of(url, params=SPOTIFY_PARAMS, headers=SPOTIFY_LOGIN) is None


@pytest.mark.parametrize(
    "endpoint",
    [
        "me",
        "me/tracks",
        "me/player",
        "playlists/37i9dQZF1DXcBWIGoYBM5M",
        "playlists/37i9dQZF1DXcBWIGoYBM5M/items",
        "shows/5CfCWKI5pZ28U0uOzXkDHe",
        "episodes/512ojhOuo1ktJprKbVcKyQ",
        "audiobooks/7iHfbu1YPACw6oZPAFJtqe",
        "browse/new-releases",
        "recommendations?seed_tracks=69kOkLUCkxIZYexIgSG8rq",
    ],
)
async def test_spotify_request_beyond_the_catalog_stays_direct(endpoint: str) -> None:
    """The account's own data, playlists, podcasts, audiobooks and browse stay direct."""
    with on_shared_app():
        route = await _route_of(
            f"{SPOTIFY_API_URL}/{endpoint}", params=SPOTIFY_PARAMS, headers=SPOTIFY_LOGIN
        )
    assert route is None


def test_url_keeps_path_and_query_byte_for_byte() -> None:
    """Path and query reach the proxy exactly as encoded, without the app's key."""
    url = URL("https://api.example.org/v2/a%2Fb/c+d?q=x%2By+z&api_key=k&n=%C3%A9", encoded=True)
    assert str(proxied_url("https://proxy.test", ROUTE, url)) == (
        "https://proxy.test/v1/demo/v2/a%2Fb/c+d?q=x%2By+z&n=%C3%A9"
    )


def test_url_strips_the_app_key_in_any_letter_case() -> None:
    """The app's key goes in any letter case; the other parameters keep their exact bytes."""
    url = URL("https://api.example.org/v2/x?API_KEY=k&Q=a%2Fb+c&Api_Key=k&n=1", encoded=True)
    assert str(proxied_url("https://proxy.test", ROUTE, url)) == (
        "https://proxy.test/v1/demo/v2/x?Q=a%2Fb+c&n=1"
    )


def test_url_without_query() -> None:
    """A URL without a query, or with only the app's key, gets no question mark."""
    for raw in ("https://api.example.org/v2/x", "https://api.example.org/v2/x?api_key=k"):
        url = URL(raw, encoded=True)
        assert str(proxied_url("https://proxy.test", ROUTE, url)) == (
            "https://proxy.test/v1/demo/v2/x"
        )


def test_headers_carry_only_the_token_and_cache_headers() -> None:
    """Only the proxy token, Accept and Accept-Language are sent to the proxy."""
    headers = CIMultiDict(
        {
            "accept": "application/json",
            "Accept-Language": "de-AT",
            "Authorization": "Bearer app-key",
            "X-Api-Key": "k",
            "User-Agent": "provider",
        }
    )
    assert proxied_headers(headers, "proxy-token") == {
        "Accept": "application/json",
        "Accept-Language": "de-AT",
        "Authorization": "Bearer proxy-token",
    }


async def _route_of(url: str, **kwargs: Any) -> Route | None:
    """Return the route of a GET as aiohttp builds it, without sending it."""

    async def _match(req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
        raise _Matched(match_route(ROUTES, req))

    async with aiohttp.ClientSession(middlewares=(_match,)) as session:
        with pytest.raises(_Matched) as matched:
            await session.get(url, **kwargs)
    return matched.value.route
