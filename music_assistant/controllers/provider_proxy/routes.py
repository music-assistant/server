"""The routing table: which direct provider requests go through the proxy, and how."""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote_plus

from aiohttp import hdrs
from yarl import URL

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from aiohttp import ClientRequest
    from multidict import MultiMapping


@dataclass(frozen=True, slots=True, kw_only=True)
class Route:
    """
    A provider the proxy serves, and which of its requests go through it.

    Header and query parameter names match in any letter case.
    """

    # the proxy's name for the provider, the first path segment after /v1/
    key: str
    # the hosts MA calls the provider at, with the port when it is not the default one
    hosts: frozenset[str] = frozenset()
    # domains whose subdomains MA calls the provider at, on the default port, for a provider
    # whose host varies; the domain itself does not match
    subdomains_of: frozenset[str] = frozenset()
    # whether the first label of the host goes into the proxy's path, as its first segment, for a
    # provider with a host per language
    subdomain_in_path: bool = False
    # the paths that go through the proxy; one without a trailing slash matches whole segments
    path_prefixes: tuple[str, ...]
    # the points the proxy charges for a request that leads a fetch from the provider
    miss_cost: int
    # paths below path_prefixes that stay direct, such as an answer that differs on every call;
    # matched like path_prefixes
    direct_paths: tuple[str, ...] = ()
    # the app's own key, which the proxy replaces by its own
    app_key_headers: frozenset[str] = frozenset()
    app_key_params: frozenset[str] = frozenset()
    # a user's own credential, or a parameter that makes the answer the user's own: a request
    # that carries one stays direct
    user_credential_headers: frozenset[str] = frozenset()
    user_credential_params: frozenset[str] = frozenset()
    # a user's login to the shared app: the proxy answers a request made on that app
    # (on_shared_app) without it, so only the direct call carries it; any other request that
    # carries it stays direct
    shared_app_login_headers: frozenset[str] = frozenset()
    # cookies the provider sets on its callers that carry no login, matched by exact name: like
    # Cloudflare's bot cookies, they do not keep a request direct
    non_login_cookies: frozenset[str] = frozenset()
    # whether the direct call spends a limit that all installs share, such as an app's key or the
    # rate limit of the User-Agent they all send; only a route whose direct call does not (no such
    # limit, or the user's own key) may fall back to it once the budget is used up
    direct_spends_shared_key: bool = True


# the cookies Wikimedia sets on every caller, for its statistics and the caller's region
_WIKIMEDIA_COOKIES: Final = frozenset(
    {"GeoIP", "NetworkProbeLimit", "WMF-Last-Access", "WMF-Last-Access-Global", "WMF-Uniq"}
)

ROUTES: Final[tuple[Route, ...]] = (
    Route(
        key="lrclib",
        hosts=frozenset({"lrclib.net"}),
        path_prefixes=("/api/get",),
        miss_cost=1,
        direct_spends_shared_key=False,
    ),
    Route(
        key="lastfm",
        hosts=frozenset({"ws.audioscrobbler.com"}),
        path_prefixes=("/2.0/",),
        miss_cost=5,
        app_key_params=frozenset({"api_key"}),
        # a lookup of a user's own listening data, which no other install shares
        user_credential_params=frozenset({"user"}),
    ),
    Route(
        key="fanarttv",
        hosts=frozenset({"webservice.fanart.tv"}),
        path_prefixes=("/v3/music/",),
        miss_cost=1,
        app_key_headers=frozenset({"api-key"}),
        user_credential_headers=frozenset({"client-key"}),
    ),
    Route(
        key="theaudiodb",
        hosts=frozenset({"www.theaudiodb.com"}),
        path_prefixes=("/api/v2/json/",),
        miss_cost=3,
        app_key_headers=frozenset({"X-API-KEY"}),
    ),
    Route(
        key="applemusic",
        hosts=frozenset({"api.music.apple.com"}),
        path_prefixes=("/v1/catalog/",),
        miss_cost=2,
        app_key_headers=frozenset({"Authorization"}),
        user_credential_headers=frozenset({"Music-User-Token"}),
    ),
    Route(
        key="archive",
        hosts=frozenset({"archive.org"}),
        path_prefixes=("/advancedsearch.php", "/metadata/"),
        miss_cost=1,
        # set by archive.org's error page for an item that is missing or unavailable at /download/
        non_login_cookies=frozenset({"abtest-identifier", "donation-identifier", "ia-csrf"}),
        direct_spends_shared_key=False,
    ),
    Route(
        key="phishin",
        hosts=frozenset({"phish.in"}),
        path_prefixes=("/api/v2/",),
        miss_cost=1,
        # the random show, a different one on every call
        direct_paths=("/api/v2/shows/random",),
        direct_spends_shared_key=False,
    ),
    Route(
        key="spotify",
        hosts=frozenset({"api.spotify.com"}),
        # the catalog, the same for every user of MA's own app; playlists stay direct, as the
        # proxy's copy would hide a change to the user's own playlist
        path_prefixes=("/v1/albums", "/v1/artists", "/v1/search", "/v1/tracks"),
        miss_cost=2,
        shared_app_login_headers=frozenset({hdrs.AUTHORIZATION}),
        # the direct call carries the user's login, but spends the quota of MA's own app
        direct_spends_shared_key=True,
    ),
    Route(
        key="radiobrowser",
        # the mirror the radios library picks by DNS on each start, such as de1.api...
        subdomains_of=frozenset({"api.radio-browser.info"}),
        # the directory; the click counter (/json/url/) stays direct, as it counts each
        # listener's address once a day
        path_prefixes=(
            "/json/countrycodes",
            "/json/languages",
            "/json/stations",
            "/json/stats",
            "/json/tags",
        ),
        miss_cost=1,
        direct_spends_shared_key=False,
    ),
    Route(
        key="tunein",
        hosts=frozenset({"opml.radiotime.com"}),
        # searches and station details; the browse menus (/Browse.ashx) stay direct, as TuneIn
        # picks their local stations by the caller's address, and so do the streams (/Tune.ashx)
        path_prefixes=("/Search.ashx", "/Describe.ashx"),
        miss_cost=1,
        # a request for a user, such as the favourites listing, which no other install shares
        user_credential_params=frozenset({"username"}),
        direct_spends_shared_key=False,
    ),
    Route(
        key="tidal",
        hosts=frozenset({"openapi.tidal.com"}),
        # the catalog, the same for every user of MA's own app in the country the request names;
        # the account's collection (/v2/userCollection...) stays direct
        path_prefixes=("/v2/albums", "/v2/artists", "/v2/searchResults", "/v2/tracks"),
        miss_cost=2,
        shared_app_login_headers=frozenset({hdrs.AUTHORIZATION}),
        # the direct call carries the user's login, but spends the quota of MA's own app
        direct_spends_shared_key=True,
    ),
    Route(
        key="wikipedia",
        # an edition per language, such as en.wikipedia.org
        subdomains_of=frozenset({"wikipedia.org"}),
        subdomain_in_path=True,
        path_prefixes=("/w/api.php",),
        miss_cost=1,
        non_login_cookies=_WIKIMEDIA_COOKIES,
        # no key, but Wikimedia limits all installs together by the User-Agent they share
        direct_spends_shared_key=True,
    ),
    Route(
        key="wikidata",
        hosts=frozenset({"www.wikidata.org"}),
        path_prefixes=("/w/api.php",),
        miss_cost=1,
        non_login_cookies=_WIKIMEDIA_COOKIES,
        # no key, but Wikimedia limits all installs together by the User-Agent they share
        direct_spends_shared_key=True,
    ),
)

# set while a provider sends requests on its shared app, see on_shared_app
_ON_SHARED_APP: ContextVar[bool] = ContextVar("ON_SHARED_APP", default=False)

# a request that carries one of these headers or query parameters, the usual carriers of a
# user's own login or signature, stays direct unless the route names it as the app's key
_CREDENTIAL_HEADERS: Final = (hdrs.AUTHORIZATION, hdrs.PROXY_AUTHORIZATION, hdrs.COOKIE)
_CREDENTIAL_PARAMS: Final = frozenset(
    {
        "access_token",
        "api_sig",
        "arl",
        "oauth_token",
        "password",
        "request_sig",
        "sig",
        "signature",
        "sk",
        "token",
        "user_auth_token",
    }
)
# the cookies of Cloudflare's bot management, which a provider behind Cloudflare sets on every
# caller and the shared sessions send back: they carry no login
_CLOUDFLARE_BOT_COOKIES: Final = frozenset({"__cf_bm", "_cfuvid", "cf_clearance"})
# the proxy refuses a path with an encoded "%", and turns an encoded "/" or "\" into a path
# separator; a path with one of them, such as a name search for a name that holds it, stays
# direct
_ENCODED_IN_PATH: Final = re.compile(r"%(?:25|2F|5C)", re.IGNORECASE)
# the proxy keys its cache on these; no other header of the request is sent to it
_FORWARDED_HEADERS: Final = (hdrs.ACCEPT, hdrs.ACCEPT_LANGUAGE)


@contextmanager
def on_shared_app(shared: bool = True) -> Generator[None]:
    """
    Mark the requests sent within the block as made on the provider's shared app.

    The shared app is the app of the provider that all installs use, of which the proxy holds
    a key too. The proxy answers such a request without the user's login to that app, for the
    paths its route names.

    :param shared: Whether the requests are made on the shared app.
    """
    token = _ON_SHARED_APP.set(shared)
    try:
        yield
    finally:
        _ON_SHARED_APP.reset(token)


def match_route(routes: tuple[Route, ...], req: ClientRequest) -> Route | None:
    """
    Return the route a request goes through the proxy by, or None when it goes directly.

    :param routes: The routing table.
    :param req: The request as the provider built it.
    """
    # a HEAD stays direct: some refusals of the proxy are told apart only by their body
    if not routes or req.method != hdrs.METH_GET or req.body or hdrs.RANGE in req.headers:
        return None
    if req.url.scheme not in ("http", "https") or _ENCODED_IN_PATH.search(req.url.raw_path):
        return None
    host = req.url.host_port_subcomponent
    for route in routes:
        if _host_matches(route, host) and _is_routable(route, req):
            return route
    return None


def proxied_url(base_url: str, route: Route, url: URL) -> URL:
    """
    Return the proxy's address of a provider URL, without the app's key.

    Path and query keep their exact encoding, as the proxy's cache key depends on it.

    :param base_url: The proxy's base URL, without a trailing slash.
    :param route: The route of the request.
    :param url: The provider URL.
    """
    query = _without_params(url.raw_query_string, route.app_key_params)
    path = url.raw_path
    if route.subdomain_in_path and url.raw_host:
        path = f"/{url.raw_host.partition('.')[0]}{path}"
    target = f"{base_url}/v1/{route.key}{path}"
    return URL(f"{target}?{query}" if query else target, encoded=True)


def proxied_headers(headers: Mapping[str, str], token: str) -> dict[str, str]:
    """
    Return the headers of the proxy request: the proxy token and the cache-relevant headers.

    :param headers: The headers of the provider request.
    :param token: The proxy access token.
    """
    forwarded = {str(name): headers[name] for name in _FORWARDED_HEADERS if name in headers}
    return {**forwarded, hdrs.AUTHORIZATION: f"Bearer {token}"}


def _holds_only_non_login_cookies(route: Route, headers: MultiMapping[str]) -> bool:
    """Return whether the Cookie headers of a request hold only cookies that carry no login."""
    names = _CLOUDFLARE_BOT_COOKIES | route.non_login_cookies
    pairs = (pair.strip() for value in headers.getall(hdrs.COOKIE, ()) for pair in value.split(";"))
    return all(pair.partition("=")[0].rstrip() in names for pair in pairs if pair)


def _host_matches(route: Route, host: str | None) -> bool:
    """Return whether a host, with the port when it is not the default one, is the route's."""
    if host is None:
        return False
    return host in route.hosts or any(host.endswith(f".{domain}") for domain in route.subdomains_of)


def _is_routable(route: Route, req: ClientRequest) -> bool:
    """Return whether a request to one of the route's hosts may go through the proxy."""
    if not any(_path_matches(req.url.raw_path, prefix) for prefix in route.path_prefixes):
        return False
    if any(_path_matches(req.url.raw_path, path) for path in route.direct_paths):
        return False
    if any(name in req.headers for name in route.user_credential_headers):
        return False
    params = {name.lower() for name in req.url.query}
    if not params.isdisjoint(name.lower() for name in route.user_credential_params):
        return False
    # the proxy goes without the app's key, which it replaces by its own, without a login to
    # the shared app on a request made on that app, and without cookies that carry no login
    left_out = {name.lower() for name in route.app_key_headers}
    if _ON_SHARED_APP.get():
        left_out.update(name.lower() for name in route.shared_app_login_headers)
    if _holds_only_non_login_cookies(route, req.headers):
        left_out.add(hdrs.COOKIE.lower())
    if any(
        name in req.headers and name.lower() not in left_out
        for name in (*_CREDENTIAL_HEADERS, *route.shared_app_login_headers)
    ):
        return False
    app_key_params = {name.lower() for name in route.app_key_params}
    return not (params & _CREDENTIAL_PARAMS) - app_key_params


def _path_matches(path: str, prefix: str) -> bool:
    """Return whether a raw path lies below a prefix, at a segment boundary."""
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(f"{prefix}/")


def _without_params(raw_query: str, names: frozenset[str]) -> str:
    """Return a raw query string without the named parameters, the rest left byte for byte."""
    if not names or not raw_query:
        return raw_query
    lowered = {name.lower() for name in names}
    return "&".join(
        pair
        for pair in raw_query.split("&")
        if unquote_plus(pair.partition("=")[0]).lower() not in lowered
    )
