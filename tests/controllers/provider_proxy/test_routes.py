"""The routing table and the rewrite of a provider request to the proxy."""

from __future__ import annotations

from multidict import CIMultiDict
from yarl import URL

from music_assistant.controllers.provider_proxy.routes import (
    ROUTES,
    Route,
    proxied_headers,
    proxied_url,
)

ROUTE = Route(
    key="demo",
    hosts=frozenset({"api.example.org"}),
    path_prefixes=("/v2/",),
    app_key_params=frozenset({"api_key"}),
)


def test_table_names_explicit_paths() -> None:
    """No route sends a whole host through the proxy: audio may live on the same host."""
    for route in ROUTES:
        assert route.path_prefixes
        assert all(prefix.startswith("/") and prefix != "/" for prefix in route.path_prefixes)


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
