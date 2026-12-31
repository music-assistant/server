"""The routing table and the rewrite of a provider request to the proxy."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import hdrs
from multidict import CIMultiDict
from radios import FilterBy, Order, RadioBrowser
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
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.providers.apple_music.api_client import AppleMusicAPIClient
from music_assistant.providers.apple_music.live_radio import LIVE_RADIO_FILTER
from music_assistant.providers.internet_archive.constants import (
    IA_DOWNLOAD_URL,
    IA_METADATA_URL,
    IA_SEARCH_URL,
    IA_SERVE_URL,
)
from music_assistant.providers.lastfm_recommendations.api_client import LastFMAPIClient
from music_assistant.providers.lrclib import DEFAULT_API_URL as LRCLIB_API_URL
from music_assistant.providers.phishin.constants import API_BASE_URL as PHISHIN_API_URL
from music_assistant.providers.spotify.session import API_URL as SPOTIFY_API_URL
from music_assistant.providers.theaudiodb import API_BASE_URL as THEAUDIODB_API_URL
from music_assistant.providers.tidal.api_client import TidalAPIClient
from music_assistant.providers.tidal.constants import AUTH_URL as TIDAL_AUTH_URL
from music_assistant.providers.tidal.constants import OPEN_API_URL as TIDAL_OPEN_API_URL
from music_assistant.providers.tidal.constants import WEB_BASE_URL as TIDAL_WEB_URL
from music_assistant.providers.tunein import API_URL as TUNEIN_API_URL
from music_assistant.providers.wikipedia import WIKIDATA_API_URL, WIKIPEDIA_API_URL

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aiohttp import ClientHandlerType, ClientRequest, ClientResponse

ROUTE = Route(
    key="demo",
    hosts=frozenset({"api.example.org"}),
    path_prefixes=("/v2/",),
    miss_cost=1,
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
RECORDING_MBID = "e0f2fd52-c48d-4e2d-a8e0-c2bf5c2c6e8a"
THEAUDIODB_KEY = {"X-API-KEY": "app-key"}
APPLE_CATALOG_URL = "https://api.music.apple.com/v1/catalog/us"
# an Internet Archive item and one of its audio files
IA_IDENTIFIER = "art_of_war_librivox"
IA_FILE = "art_of_war_01-02_sun_tzu.mp3"
# a search and the metadata of an item, as the Internet Archive provider asks for them
IA_LOOKUPS: list[tuple[str, dict[str, Any]]] = [
    (
        IA_SEARCH_URL,
        {
            "output": "json",
            "rows": 16,
            "page": 1,
            "q": "creator:(sun tzu) AND (mediatype:audio OR mediatype:etree)",
            "sort": "downloads desc",
        },
    ),
    (f"{IA_METADATA_URL}/{IA_IDENTIFIER}", {}),
]
# the cookies of archive.org's error page for an item that is missing or unavailable at
# /download/, with shortened values
IA_ERROR_PAGE_COOKIES = [
    "ia-csrf=a1; Max-Age=2592000; path=/; domain=.archive.org; secure; HttpOnly; SameSite=Lax",
    "donation-identifier=b2; Max-Age=31536000; path=/; domain=.archive.org",
    "abtest-identifier=c3; Max-Age=31536000; path=/; domain=.archive.org",
]
# a Spotify request as the provider sends it, with the user's login
SPOTIFY_LOGIN = {"Authorization": "Bearer user-token"}
SPOTIFY_PARAMS = {"market": "NL", "country": "NL"}
# a mirror the radios library may pick by DNS, and a station's UUID
RADIOBROWSER_MIRROR = "de1.api.radio-browser.info"
STATION_UUID = "96062a7b-0601-11e8-ae97-52543be04c81"
# the parameters the TuneIn provider adds to each of its requests, and a TuneIn station
TUNEIN_PARAMS = {"formats": "ogg,aac,wma,mp3,hls", "partnerId": "1", "render": "json"}
TUNEIN_STATION = "s34682"
# the bot cookie on TuneIn's answers, as Cloudflare sets it in front of opml.radiotime.com
TUNEIN_BOT_COOKIE = (
    "__cf_bm=a1.b2-1765000000-1.0.1.1-c3; HttpOnly; SameSite=None; Partitioned; Secure; "
    "Path=/; Domain=radiotime.com; Max-Age=1800"
)
# a Tidal playlist, which MA reads from the unofficial API
TIDAL_PLAYLIST = "abd35446-6a67-4f2b-9f92-0636742c63cb"
# the lookups of the Wikipedia provider: the lead of an article and the titles of an entity
WIKIPEDIA_LOOKUP = {
    "action": "query",
    "prop": "extracts",
    "exintro": "true",
    "explaintext": "true",
    "redirects": "1",
    "titles": "Nirvana (band)",
    "format": "json",
}
WIKIDATA_LOOKUP = {
    "action": "wbgetentities",
    "ids": "Q11649",
    "props": "sitelinks",
    "sitefilter": "enwiki|nowiki",
    "format": "json",
}
# the cookies Wikimedia sets on an answer of en.wikipedia.org, with shortened values and
# relative lifetimes, so that no cookie is ever expired when the test runs
WIKIPEDIA_COOKIES = [
    "WMF-Last-Access=30-Dec-2026;Path=/;HttpOnly;secure;Max-Age=2764800",
    "WMF-Last-Access-Global=30-Dec-2026;Path=/;Domain=.wikipedia.org;HttpOnly;secure;"
    "Max-Age=2764800",
    "GeoIP=XX:YY:Town:0.00:0.00:v4; Path=/; secure; Domain=.wikipedia.org",
    "NetworkProbeLimit=0.001;Path=/;Secure;SameSite=None;Max-Age=3600",
    "WMF-Uniq=a1;Domain=.wikipedia.org;Path=/;HttpOnly;secure;SameSite=None;Max-Age=31536000",
]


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


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("get_chart_top_artists", ()),
        ("get_chart_top_tracks", ()),
        ("get_tag_top_artists", ("rock",)),
        ("get_tag_top_albums", ("rock",)),
        ("get_tag_top_tracks", ("rock",)),
        ("get_geo_top_artists", ("Netherlands",)),
        ("get_geo_top_tracks", ("Netherlands",)),
        ("get_similar_artists", ("Daft Punk", ARTIST_MBID)),
        ("get_similar_tracks", ("Daft Punk", "Get Lucky")),
        ("get_artist_top_tracks", ("Daft Punk",)),
        ("get_artist_top_tags", ("Daft Punk",)),
    ],
)
@pytest.mark.parametrize("api_key", [None, "own-key"], ids=["app_key", "own_key"])
async def test_lastfm_shared_lookup_is_routed(
    method: str, args: tuple[str, ...], api_key: str | None
) -> None:
    """A Last.fm lookup that every install shares goes through the proxy, also with an own key."""
    route = await _lastfm_route_of(method, *args, api_key=api_key)
    assert route is not None
    assert route.key == "lastfm"


async def test_lastfm_user_lookup_stays_direct() -> None:
    """A lookup of a user's own listening data stays direct, unlike a shared one."""
    assert await _lastfm_route_of("get_chart_top_artists") is not None
    assert await _lastfm_route_of("get_user_top_artists", "someone") is None


@pytest.mark.parametrize(
    ("method", "params"),
    [
        (hdrs.METH_POST, {"method": "track.scrobble", "api_key": "k", "sk": "s", "api_sig": "x"}),
        (
            hdrs.METH_GET,
            {"method": "auth.getSession", "api_key": "k", "token": "t", "api_sig": "x"},
        ),
    ],
    ids=["scrobble", "signed_get"],
)
async def test_lastfm_scrobbler_stays_direct(method: str, params: dict[str, str]) -> None:
    """A signed request, as the scrobbler sends them, stays direct, unlike a shared lookup."""
    url = "https://ws.audioscrobbler.com/2.0/"
    assert await _route_of(url, params={"method": "chart.getTopArtists", "api_key": "k"})
    if method == hdrs.METH_POST:
        assert await _route_of(url, method=method, data=params) is None
    else:
        assert await _route_of(url, method=method, params=params) is None


@pytest.mark.parametrize("path", [ARTIST_MBID, f"albums/{RELEASE_GROUP_MBID}"])
async def test_fanarttv_lookup_is_routed(path: str) -> None:
    """An artist or album artwork lookup with the app's key goes through the proxy."""
    route = await _route_of(f"{FANART_URL}/{path}", headers={"api-key": "app-key"})
    assert route is not None
    assert route.key == "fanarttv"


async def test_fanarttv_lookup_with_personal_key_stays_direct() -> None:
    """An artwork lookup with the user's personal key stays direct."""
    headers = {"api-key": "app-key", "client-key": "personal-key"}
    assert await _route_of(f"{FANART_URL}/{ARTIST_MBID}", headers=headers) is None


@pytest.mark.parametrize(
    "endpoint",
    [
        f"lookup/artist_mb/{ARTIST_MBID}",
        f"lookup/album_mb/{RELEASE_GROUP_MBID}",
        f"lookup/track_mb/{RECORDING_MBID}",
        "lookup/album/2115888",
        "lookup/track/32793500",
        f"search/album/{quote('Random Access Memories', safe='')}",
        f"search/track/{quote('Get Lucky (Radio Edit)', safe='')}",
    ],
)
async def test_theaudiodb_lookup_is_routed(endpoint: str) -> None:
    """A lookup or a name search with the app's key goes through the proxy."""
    route = await _route_of(f"{THEAUDIODB_API_URL}/{endpoint}", headers=THEAUDIODB_KEY)
    assert route is not None
    assert route.key == "theaudiodb"


@pytest.mark.parametrize("kind", ["album", "track"])
@pytest.mark.parametrize("name", ["AC/DC Live", "100% Hits", "Back\\Slash"])
async def test_theaudiodb_name_search_with_an_encoded_character_stays_direct(
    kind: str, name: str
) -> None:
    """A name search for a name with a "%", "/" or backslash stays direct: the proxy changes it."""
    url = f"{THEAUDIODB_API_URL}/search/{kind}/{quote(name, safe='')}"
    assert await _route_of(url, headers=THEAUDIODB_KEY) is None


@pytest.mark.parametrize(
    "url",
    [
        # the apex host, which redirects to www
        f"https://theaudiodb.com/api/v2/json/lookup/artist_mb/{ARTIST_MBID}",
        "https://www.theaudiodb.com/api/v1/json/123/search.php?s=coldplay",
        "https://r2.theaudiodb.com/images/media/artist/thumb/coldplay.jpg",
    ],
)
async def test_theaudiodb_request_beyond_the_v2_api_stays_direct(url: str) -> None:
    """A request outside TheAudioDB's v2 API at its www host stays direct."""
    assert await _route_of(url, headers=THEAUDIODB_KEY) is None


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("catalog/us/search", {"term": "daft punk", "types": "artists,songs", "limit": 5}),
        ("catalog/us/artists/5468295", {"views": "similar-artists"}),
        ("catalog/us/albums/617154241", {"include": "artists"}),
        ("catalog/us/songs", {"include": "artists,albums", "filter[isrc]": "USQX91300104"}),
        ("catalog/us/artists/5468295/albums", {"limit": 100, "offset": 0}),
        ("catalog/us/playlists/pl.f4d106fed2bd41149aaacabb233eb5eb", {}),
        ("catalog/us/stations", {"filter[featured]": LIVE_RADIO_FILTER}),
    ],
)
async def test_apple_music_catalog_request_is_routed(endpoint: str, params: dict[str, Any]) -> None:
    """A catalog request of the Apple Music client, with the app's developer token, is routed."""
    route = await _apple_route_of(hdrs.METH_GET, endpoint, **params)
    assert route is not None
    assert route.key == "applemusic"


@pytest.mark.parametrize(
    ("method", "endpoint", "params"),
    [
        (hdrs.METH_GET, "me/storefront", {"l": "en"}),
        (hdrs.METH_GET, "me/library/songs", {"limit": 100, "offset": 0}),
        (hdrs.METH_GET, "me/ratings/songs", {"ids": "617154366"}),
        (hdrs.METH_GET, "play/assets", {"keyFormat": "web", "id": "ra.1740613859"}),
        (hdrs.METH_POST, "me/stations/next-tracks/ra.617154366", {"include": "artists"}),
        (hdrs.METH_POST, "me/library", {"ids[songs]": "617154366"}),
    ],
)
async def test_apple_music_account_request_stays_direct(
    method: str, endpoint: str, params: dict[str, Any]
) -> None:
    """A library, station or stream request of the Apple Music client stays direct."""
    assert await _apple_route_of(method, endpoint, **params) is None


async def test_apple_music_catalog_request_with_user_token_stays_direct() -> None:
    """A catalog request that carries the user's Music-User-Token stays direct."""
    headers = {"Authorization": "Bearer app-token", "Music-User-Token": "user-token"}
    assert await _route_of(f"{APPLE_CATALOG_URL}/songs/617154366", headers=headers) is None


@pytest.mark.parametrize(
    ("method", "url"),
    [
        (hdrs.METH_POST, "https://play.music.apple.com/WebObjects/MZPlay.woa/wa/webPlayback"),
        (
            hdrs.METH_POST,
            "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/acquireWebPlaybackLicense",
        ),
        (
            hdrs.METH_GET,
            "https://aod-ssl.itunes.apple.com/itunes-assets/x/mzaf_A397010985.cphq.aac.wa.m3u8",
        ),
        # the check whether Apple still accepts the app's developer token
        (hdrs.METH_GET, "https://api.music.apple.com/v1/test"),
    ],
)
async def test_apple_music_playback_and_token_check_stay_direct(method: str, url: str) -> None:
    """Playback, license and HLS requests and the developer token check stay direct."""
    headers = {"Authorization": "Bearer app-token"}
    assert await _route_of(url, method=method, headers=headers) is None


@pytest.mark.parametrize(("url", "params"), IA_LOOKUPS)
async def test_internet_archive_search_and_metadata_are_routed(
    url: str, params: dict[str, Any]
) -> None:
    """A search or the metadata of an item goes through the proxy."""
    route = await _route_of(url, params=params)
    assert route is not None
    assert route.key == "archive"


@pytest.mark.parametrize(
    "url",
    [
        f"{IA_DOWNLOAD_URL}/{IA_IDENTIFIER}/{IA_FILE}",
        f"{IA_SERVE_URL}/{IA_IDENTIFIER}/{IA_FILE}",
        f"{IA_DOWNLOAD_URL}/{IA_IDENTIFIER}/__ia_thumb.jpg",
    ],
)
async def test_internet_archive_file_stays_direct(url: str) -> None:
    """A file stays direct, also fetched without a Range header, as the provider streams audio."""
    assert await _route_of(url) is None


@pytest.mark.parametrize(("url", "params"), IA_LOOKUPS)
async def test_internet_archive_lookup_after_a_download_error_is_routed(
    url: str, params: dict[str, Any]
) -> None:
    """A lookup is routed with the cookies the error page of a download left in the jar."""
    cookies: list[str] = []

    async def raise_matched(req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
        cookies.extend(req.headers.getall(hdrs.COOKIE, ()))
        raise _Matched(match_route(ROUTES, req))

    async with aiohttp.ClientSession(middlewares=(raise_matched,)) as session:
        session.cookie_jar.update_cookies_from_headers(
            IA_ERROR_PAGE_COOKIES, URL(f"{IA_DOWNLOAD_URL}/{IA_IDENTIFIER}/{IA_FILE}")
        )
        with pytest.raises(_Matched) as matched:
            await session.get(url, params=params)
    sent = {pair.partition("=")[0] for value in cookies for pair in value.split("; ")}
    assert sent == {"abtest-identifier", "donation-identifier", "ia-csrf"}
    assert matched.value.route is not None
    assert matched.value.route.key == "archive"


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("shows/1997-11-22", {}),
        ("shows", {"audio_status": "complete_or_partial", "sort": "date:desc", "per_page": 100}),
        ("search/Tweezer", {"audio_status": "complete_or_partial"}),
        ("tracks", {"song_slug": "tweezer", "per_page": 50, "sort": "likes_count:desc"}),
        ("years", {}),
    ],
)
async def test_phishin_api_request_is_routed(endpoint: str, params: dict[str, Any]) -> None:
    """A request to Phish.in's API goes through the proxy."""
    route = await _route_of(f"{PHISHIN_API_URL}/{endpoint}", params=params)
    assert route is not None
    assert route.key == "phishin"


async def test_phishin_random_show_stays_direct() -> None:
    """The random show, a different one on every call, stays direct; a show by date is routed."""
    assert await _route_of(f"{PHISHIN_API_URL}/shows/random") is None
    route = await _route_of(f"{PHISHIN_API_URL}/shows/1997-11-22")
    assert route is not None
    assert route.key == "phishin"


async def test_phishin_recording_stays_direct() -> None:
    """A recording, at Phish.in's host outside its API, stays direct."""
    assert await _route_of("https://phish.in/blob/lqdwh06681xv970zy3b8tjw19g2e.mp3") is None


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


@pytest.mark.parametrize(
    ("host", "routed"),
    [
        ("de1.api.radio-browser.info", True),
        ("all.api.radio-browser.info", True),
        ("a.b.api.radio-browser.info", True),
        ("api.radio-browser.info", False),
        ("evil-api.radio-browser.info", False),
        ("api.radio-browser.info.example.com", False),
        ("evil-api.radio-browser.info.example.com", False),
        ("de1.api.radio-browser.info:8443", False),
    ],
)
async def test_subdomains_match_at_a_label_boundary(host: str, routed: bool) -> None:
    """A route's subdomains_of matches the subdomains on the default port, nothing else."""
    route = Route(
        key="demo",
        subdomains_of=frozenset({"api.radio-browser.info"}),
        path_prefixes=("/json/",),
        miss_cost=1,
    )
    async with aiohttp.ClientSession(middlewares=(_raise_matched_by((route,)),)) as session:
        with pytest.raises(_Matched) as matched:
            await session.get(f"https://{host}/json/stats")
    assert (matched.value.route is route) is routed


@pytest.mark.parametrize(
    "lookup",
    [
        lambda radios: radios.stats(),
        lambda radios: radios.search(name="radio 1", limit=10),
        lambda radios: radios.stations(
            hide_broken=True, limit=1000, order=Order.CLICK_COUNT, reverse=True
        ),
        lambda radios: radios.stations(
            filter_by=FilterBy.COUNTRY_CODE_EXACT,
            filter_term="NL",
            hide_broken=True,
            limit=1000,
            order=Order.CLICK_COUNT,
            reverse=True,
        ),
        lambda radios: radios.station(uuid=STATION_UUID),
        lambda radios: radios.countries(order=Order.NAME, hide_broken=True, limit=1000),
        lambda radios: radios.languages(
            order=Order.STATION_COUNT, reverse=True, hide_broken=True, limit=1000
        ),
        lambda radios: radios.tags(
            hide_broken=True, order=Order.STATION_COUNT, reverse=True, limit=100
        ),
    ],
    ids=["stats", "search", "stations", "by_country", "station", "countries", "languages", "tags"],
)
async def test_radiobrowser_directory_lookup_is_routed(
    lookup: Callable[[RadioBrowser], Awaitable[Any]],
) -> None:
    """A directory lookup of the RadioBrowser provider at its mirror goes through the proxy."""
    route = await _radiobrowser_route_of(lookup)
    assert route is not None
    assert route.key == "radiobrowser"


async def test_radiobrowser_click_counter_and_streams_stay_direct() -> None:
    """The click counter at the same mirror and the station's stream stay direct."""
    assert await _radiobrowser_route_of(lambda radios: radios.station(uuid=STATION_UUID))
    assert (
        await _radiobrowser_route_of(lambda radios: radios.station_click(uuid=STATION_UUID)) is None
    )
    assert await _route_of("https://icecast.omroep.nl/radio1-bb-mp3") is None


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("Search.ashx", {"query": "jazz"}),
        ("Describe.ashx", {"c": "composite", "detail": "listing", "id": TUNEIN_STATION}),
    ],
)
async def test_tunein_search_and_station_details_are_routed(
    endpoint: str, params: dict[str, str]
) -> None:
    """A search and the details of a station go through the proxy, unless asked for a user."""
    url = f"{TUNEIN_API_URL}/{endpoint}"
    route = await _route_of(url, params=params | TUNEIN_PARAMS)
    assert route is not None
    assert route.key == "tunein"
    assert await _route_of(url, params=params | TUNEIN_PARAMS | {"username": "someone"}) is None


@pytest.mark.parametrize(
    ("url", "params"),
    [
        # the root menu, as the provider asks for it
        (f"{TUNEIN_API_URL}/Browse.ashx", TUNEIN_PARAMS),
        # the local stations and a genre page with its local ones, which TuneIn picks by the
        # caller's address, at the links of its root menu
        (
            "http://opml.radiotime.com/Browse.ashx?c=local&formats=ogg,aac,wma,mp3,hls&partnerId=1",
            {"render": "json"},
        ),
        (
            "http://opml.radiotime.com/Browse.ashx?id=g11&filter=s&formats=ogg,aac,wma,mp3,hls",
            {"render": "json"},
        ),
        # the stream addresses of a station
        (f"{TUNEIN_API_URL}/Tune.ashx", {"id": TUNEIN_STATION} | TUNEIN_PARAMS),
        # the user's favourites
        (f"{TUNEIN_API_URL}/Browse.ashx", {"c": "presets", "username": "someone"} | TUNEIN_PARAMS),
    ],
)
async def test_tunein_browse_streams_and_favourites_stay_direct(
    url: str, params: dict[str, str]
) -> None:
    """The browse menus, the stream addresses of a station and the favourites stay direct."""
    assert await _route_of(url, params=params) is None


@pytest.mark.parametrize(
    ("cookie", "routed"),
    [
        ("__cf_bm=a1.b2-1765000000", True),
        ("__cf_bm=a1; _cfuvid=b2; cf_clearance=c3", True),
        ("__cf_bm=a1; session=user", False),
        ("session=user", False),
        # cookie names match exactly
        ("__CF_BM=a1", False),
        ("__cf_bm_session=a1", False),
    ],
)
async def test_only_cloudflare_bot_cookies_are_no_login(cookie: str, routed: bool) -> None:
    """A request with only Cloudflare's bot cookies is routed; any other cookie keeps it direct."""
    async with aiohttp.ClientSession(middlewares=(_raise_matched_by((ROUTE,)),)) as session:
        with pytest.raises(_Matched) as matched:
            await session.get("https://api.example.org/v2/x", headers={hdrs.COOKIE: cookie})
    assert (matched.value.route is ROUTE) is routed


@pytest.mark.parametrize(
    ("cookie", "routed"),
    [
        ("visitor=a1", True),
        ("visitor=a1; __cf_bm=b2", True),
        ("visitor=a1; session=user", False),
    ],
)
async def test_route_names_its_own_cookies_without_login(cookie: str, routed: bool) -> None:
    """A request with only the route's own cookies without login, or Cloudflare's, is routed."""
    route = replace(ROUTE, non_login_cookies=frozenset({"visitor"}))
    async with aiohttp.ClientSession(middlewares=(_raise_matched_by((route,)),)) as session:
        with pytest.raises(_Matched) as matched:
            await session.get("https://api.example.org/v2/x", headers={hdrs.COOKIE: cookie})
    assert (matched.value.route is route) is routed


async def test_tunein_search_with_the_bot_cookie_of_an_earlier_answer_is_routed() -> None:
    """A search is routed with the bot cookie an earlier answer of TuneIn left in the jar."""
    cookies: list[str] = []

    async def raise_matched(req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
        cookies.extend(req.headers.getall(hdrs.COOKIE, ()))
        raise _Matched(match_route(ROUTES, req))

    async with aiohttp.ClientSession(middlewares=(raise_matched,)) as session:
        session.cookie_jar.update_cookies_from_headers(
            [TUNEIN_BOT_COOKIE], URL(f"{TUNEIN_API_URL}/Tune.ashx")
        )
        with pytest.raises(_Matched) as matched:
            await session.get(
                f"{TUNEIN_API_URL}/Search.ashx", params={"query": "jazz"} | TUNEIN_PARAMS
            )
    assert cookies == ["__cf_bm=a1.b2-1765000000-1.0.1.1-c3"]
    assert matched.value.route is not None
    assert matched.value.route.key == "tunein"


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("searchResults", {"filter[query]": "daft punk"}),
        ("albums/20115556", {"include": "artists,coverArt,genres"}),
        ("albums", {"filter[barcodeId]": "886443927087"}),
        ("albums/20115556/relationships/items", {"page[cursor]": "3nI1Esi"}),
        ("artists/8847", {"include": "profileArt,biography"}),
        ("artists/8847/relationships/albums", {"replaceMedia": "albums"}),
        ("artists/8847/relationships/tracks", {"collapseBy": "FINGERPRINT"}),
        ("artists/8847/relationships/similarArtists", {}),
        ("tracks", {"filter[isrc]": "USQX91300108"}),
        ("tracks/20115564", {"include": "genres,credits,lyrics"}),
        ("tracks/20115564/relationships/similarTracks", {}),
    ],
)
async def test_tidal_catalog_request_is_routed(endpoint: str, params: dict[str, str]) -> None:
    """A catalog request of MA's own Tidal app that names the country goes through the proxy."""
    route = await _tidal_route_of(lambda client: client.get_jsonapi(endpoint, params=params))
    assert route is not None
    assert route.key == "tidal"


async def test_tidal_request_without_a_country_stays_direct() -> None:
    """
    A catalog request without the account's country stays direct.

    The proxy's token would answer it for a default country instead. A request with the
    user's login that is not marked as made on MA's own app stays direct too.
    """
    route = await _tidal_route_of(lambda client: client.get_jsonapi("albums/1"), country=None)
    assert route is None
    url = f"{TIDAL_OPEN_API_URL}/albums/1"
    headers = {"Authorization": "Bearer user-token"}
    assert await _route_of(url, params={"countryCode": "NL"}, headers=headers) is None


@pytest.mark.parametrize(
    "send",
    [
        lambda client: client.get_jsonapi("userCollectionTracks/me/relationships/items"),
        lambda client: client.get_jsonapi("userCollectionAlbums/me/relationships/items"),
        lambda client: client.get_jsonapi("userCollectionArtists/me/relationships/items"),
        lambda client: client.get_jsonapi("userCollectionPlaylists/me/relationships/items"),
        lambda client: client.write_jsonapi(
            "POST", "userCollectionTracks/me/relationships/items", {"data": []}
        ),
        lambda client: client.write_jsonapi(
            "DELETE", "userCollectionAlbums/me/relationships/items", {"data": []}
        ),
        lambda client: client.get("sessions"),
        lambda client: client.get(f"playlists/{TIDAL_PLAYLIST}"),
        lambda client: client.get(f"playlists/{TIDAL_PLAYLIST}/tracks", params={"limit": 200}),
        lambda client: client.get("pages/mix", params={"mixId": "0123abc"}),
        lambda client: client.get("pages/home", base_url=TIDAL_WEB_URL),
        lambda client: client.get(
            "tracks/20115564/playbackinfopostpaywall", params={"playbackmode": "STREAM"}
        ),
    ],
    ids=[
        "collection_tracks",
        "collection_albums",
        "collection_artists",
        "collection_playlists",
        "collection_add",
        "collection_remove",
        "session",
        "playlist",
        "playlist_tracks",
        "mix",
        "page",
        "playback",
    ],
)
async def test_tidal_request_beyond_the_catalog_stays_direct(
    send: Callable[[TidalAPIClient], Awaitable[Any]],
) -> None:
    """The account's collection and its writes, and the unofficial API, stay direct."""
    assert await _tidal_route_of(send) is None


@pytest.mark.parametrize("endpoint", ["device_authorization", "token"])
async def test_tidal_login_stays_direct(endpoint: str) -> None:
    """The device login and the token refresh at Tidal's auth host stay direct."""
    url = f"{TIDAL_AUTH_URL}/{endpoint}"
    assert await _route_of(url, hdrs.METH_POST, data={"client_id": "app"}) is None


@pytest.mark.parametrize(
    ("url", "params", "key"),
    [
        (WIKIPEDIA_API_URL.format(edition="en"), WIKIPEDIA_LOOKUP, "wikipedia"),
        (WIKIPEDIA_API_URL.format(edition="no"), WIKIPEDIA_LOOKUP, "wikipedia"),
        (WIKIDATA_API_URL, WIKIDATA_LOOKUP, "wikidata"),
    ],
)
async def test_wikimedia_lookup_is_routed(url: str, params: dict[str, str], key: str) -> None:
    """The lead of an article and the titles of an entity go through the proxy."""
    route = await _route_of(url, params=params)
    assert route is not None
    assert route.key == key


@pytest.mark.parametrize(
    "url",
    [
        "https://en.wikipedia.org/wiki/Nirvana_(band)",
        "https://en.wikipedia.org/w/index.php",
        "https://wikipedia.org/w/api.php",
        "https://www.wikidata.org/wiki/Q11649",
    ],
)
async def test_wikimedia_request_beyond_the_api_stays_direct(url: str) -> None:
    """Only the API of an edition and of Wikidata goes through the proxy."""
    assert await _route_of(url, params=WIKIPEDIA_LOOKUP) is None


async def test_wikipedia_lookup_with_the_cookies_of_an_earlier_answer_is_routed() -> None:
    """A lookup is routed with the cookies an earlier answer of Wikipedia left in the jar."""
    cookies: list[str] = []

    async def raise_matched(req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
        cookies.extend(req.headers.getall(hdrs.COOKIE, ()))
        raise _Matched(match_route(ROUTES, req))

    url = WIKIPEDIA_API_URL.format(edition="en")
    async with aiohttp.ClientSession(middlewares=(raise_matched,)) as session:
        session.cookie_jar.update_cookies_from_headers(WIKIPEDIA_COOKIES, URL(url))
        with pytest.raises(_Matched) as matched:
            await session.get(url, params=WIKIPEDIA_LOOKUP)
    sent = {pair.partition("=")[0] for value in cookies for pair in value.split("; ")}
    assert sent == {
        "GeoIP",
        "NetworkProbeLimit",
        "WMF-Last-Access",
        "WMF-Last-Access-Global",
        "WMF-Uniq",
    }
    assert matched.value.route is not None
    assert matched.value.route.key == "wikipedia"


async def test_wikipedia_lookup_with_a_login_cookie_stays_direct() -> None:
    """A Wikimedia login among the cookies keeps a lookup direct."""
    url = WIKIPEDIA_API_URL.format(edition="en")
    cookie = {hdrs.COOKIE: "WMF-Uniq=a1; centralauth_Session=s1"}
    assert await _route_of(url, params=WIKIPEDIA_LOOKUP, headers=cookie) is None


def test_url_puts_the_subdomain_in_the_path() -> None:
    """A route with a host per language names the language as the first segment of the path."""
    route = next(route for route in ROUTES if route.key == "wikipedia")
    url = URL("https://no.wikipedia.org/w/api.php?titles=A%26B&format=json", encoded=True)
    assert str(proxied_url("https://proxy.test", route, url)) == (
        "https://proxy.test/v1/wikipedia/no/w/api.php?titles=A%26B&format=json"
    )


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


async def _route_of(url: str, method: str = hdrs.METH_GET, **kwargs: Any) -> Route | None:
    """Return the route of a request as aiohttp builds it, without sending it."""
    async with aiohttp.ClientSession(middlewares=(_raise_matched,)) as session:
        with pytest.raises(_Matched) as matched:
            await session.request(method, url, **kwargs)
    return matched.value.route


async def _apple_route_of(method: str, endpoint: str, **params: Any) -> Route | None:
    """Return the route of an Apple Music API request as the provider's client builds it."""
    provider = MagicMock()
    provider.music_app_token = "app-token"
    provider.music_user_token = "user-token"
    async with aiohttp.ClientSession(middlewares=(_raise_matched,)) as session:
        provider.mass.http_session = session
        client = AppleMusicAPIClient(provider)
        # its own throttler, so a cooldown another test left on the shared one does not wait
        client.throttler = ThrottlerManager(rate_limit=1, period=0.25)
        send = client.post_data if method == hdrs.METH_POST else client.get_data
        with pytest.raises(_Matched) as matched:
            await send(endpoint, **params)
    return matched.value.route


async def _lastfm_route_of(method: str, *args: str, api_key: str | None = None) -> Route | None:
    """Return the route of a Last.fm lookup as the recommendations provider's client builds it."""
    provider = MagicMock()
    provider.config.get_value.return_value = api_key
    async with aiohttp.ClientSession(middlewares=(_raise_matched,)) as session:
        provider.mass.http_session = session
        client = LastFMAPIClient(provider)
        # its own throttler, so a cooldown another test left on the shared one does not wait
        client.throttler = ThrottlerManager(rate_limit=100, period=1)
        with pytest.raises(_Matched) as matched:
            await getattr(client, method)(*args)
    return matched.value.route


async def _radiobrowser_route_of(
    lookup: Callable[[RadioBrowser], Awaitable[Any]],
) -> Route | None:
    """Return the route of a request as the radios library builds it at a mirror."""
    async with aiohttp.ClientSession(middlewares=(_raise_matched,)) as session:
        radios = RadioBrowser(user_agent=MASS_USER_AGENT, session=session)
        # the mirror the library would otherwise pick by DNS
        radios._host = RADIOBROWSER_MIRROR
        with pytest.raises(_Matched) as matched:
            await lookup(radios)
    return matched.value.route


async def _tidal_route_of(
    send: Callable[[TidalAPIClient], Awaitable[Any]], country: str | None = "NL"
) -> Route | None:
    """
    Return the route of a Tidal API request as the provider's client builds it.

    :param send: Sends the request with the client.
    :param country: The account's country, None while it is unknown.
    """
    provider = MagicMock()
    provider.auth.ensure_valid_token = AsyncMock(return_value=True)
    provider.auth.access_token = "user-token"
    provider.auth.session_id = "session"
    provider.auth.country_code = country
    provider.mass.metadata.locale = "en_US"
    async with aiohttp.ClientSession(middlewares=(_raise_matched,)) as session:
        provider.mass.http_session = session
        client = TidalAPIClient(provider)
        # its own throttler, so a cooldown another test left on the shared one does not wait
        client.throttler = ThrottlerManager(rate_limit=100, period=1)
        with pytest.raises(_Matched) as matched:
            await send(client)
    return matched.value.route


async def _raise_matched(req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
    """End a request with the route it matched, before it connects."""
    raise _Matched(match_route(ROUTES, req))


def _raise_matched_by(
    table: tuple[Route, ...],
) -> Callable[[ClientRequest, ClientHandlerType], Awaitable[ClientResponse]]:
    """Return a middleware that ends a request with the route of a table it matched."""

    async def raise_matched(req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
        raise _Matched(match_route(table, req))

    return raise_matched
