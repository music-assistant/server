"""Last.fm's lookups through the provider proxy, as the recommendations provider sends them."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from aiohttp.test_utils import TestServer
from music_assistant_models.errors import RateLimited, ResourceTemporarilyUnavailable

from music_assistant.controllers.provider_proxy import routes
from music_assistant.controllers.provider_proxy.constants import PROXY_URL_ENV
from music_assistant.controllers.provider_proxy.controller import ProxyBudgetUsedUpError
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.providers.lastfm_recommendations import api_client
from music_assistant.providers.lastfm_recommendations.api_client import LastFMAPIClient
from music_assistant.testing import full_mass_context

from .conftest import BUDGET_429, Answer, FakeProvider, make_route

if TYPE_CHECKING:
    import pathlib

    from aiohttp import ClientSession
    from yarl import URL

    from .conftest import Rig

LASTFM_ROUTE = next(route for route in routes.ROUTES if route.key == "lastfm")
APP_KEY = "app-key"
# the proxy's body for a failed call to a provider it holds a key of
UPSTREAM_FAILED = {"error": "Upstream request failed"}


@pytest.fixture(autouse=True)
def app_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the client a built-in key, so a test can tell where it went."""
    monkeypatch.setattr(api_client, "_DEFAULT_API_KEY", APP_KEY)


@pytest.fixture
async def lastfm(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the Last.fm route, and Last.fm at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(LASTFM_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    return rig


async def test_shared_lookup_goes_without_the_app_key(lastfm: Rig) -> None:
    """The proxy answers a chart lookup, which never carries the app's key there."""
    rig = lastfm
    rig.proxy.answers.append(Answer(body={"artists": {"artist": [{"name": "Muse"}]}}))
    assert await _make_client(rig).get_chart_top_artists() == [{"name": "Muse"}]
    [seen] = rig.proxy.requests
    assert seen.raw_path == "/v1/lastfm/2.0/?limit=10&method=chart.getTopArtists&format=json"
    assert rig.provider.requests == []


async def test_user_lookup_goes_direct(lastfm: Rig) -> None:
    """A lookup of a user's own listening data goes directly, with the app's key."""
    rig = lastfm
    assert await _make_client(rig).get_user_top_artists("someone") == []
    assert rig.proxy.requests == []
    [seen] = rig.provider.requests
    assert "user=someone" in seen.raw_path
    assert f"api_key={APP_KEY}" in seen.raw_path


async def test_own_key_serves_only_the_direct_call(lastfm: Rig) -> None:
    """A user's own key goes through the proxy without the key, which only the direct call carries."""
    rig = lastfm
    rig.proxy.answers.append(Answer(502, {"X-Cache": "MISS"}, UPSTREAM_FAILED))
    assert await _make_client(rig, api_key="own-key").get_chart_top_tracks() == []
    [proxied] = rig.proxy.requests
    assert "api_key" not in proxied.raw_path
    [direct] = rig.provider.requests
    assert "api_key=own-key" in direct.raw_path


async def test_relayed_error_is_a_failed_call(lastfm: Rig) -> None:
    """A failed call the proxy relays with its own error body fails the lookup, nothing more."""
    rig = lastfm
    rig.proxy.default_answer = Answer(503, {"X-Cache": "MISS"}, UPSTREAM_FAILED)
    client = _make_client(rig)
    assert await client.get_chart_top_artists() == []
    assert await client.get_similar_artists("Radiohead") == []
    with pytest.raises(ResourceTemporarilyUnavailable, match="Upstream request failed"):
        await client.get_artist_top_tracks("Radiohead")
    assert rig.provider.requests == []


async def test_proxy_rate_limit_holds_back_every_request(lastfm: Rig) -> None:
    """A 429 of the proxy's Last.fm pacing holds back every request for its Retry-After."""
    rig = lastfm
    rig.proxy.answers.append(Answer(429, {"X-Cache": "MISS", "Retry-After": "2"}, UPSTREAM_FAILED))
    client = _make_client(rig)
    with pytest.raises(RateLimited) as err:
        await client.get_artist_top_tracks("Radiohead")
    assert err.value.backoff_time == 2
    assert 1 < client.throttler.cooldown_remaining <= 2
    with pytest.raises(RateLimited):
        await client.get_artist_top_tracks("Radiohead")
    assert len(rig.proxy.requests) == 1
    assert rig.provider.requests == []


async def test_used_up_budget_holds_back_user_lookups(lastfm: Rig) -> None:
    """A user lookup waits out a used-up budget: its direct call spends MA's shared key."""
    rig = lastfm
    client = _make_client(rig)
    rig.proxy.answers.append(BUDGET_429)
    with pytest.raises(ProxyBudgetUsedUpError):
        await client.get_artist_top_tracks("Radiohead")
    # a failing proxy sends nothing directly during the wait either
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    assert await client.get_similar_artists("Radiohead") == []
    assert rig.provider.requests == []
    assert rig.counters() == {"budget_limited": 2}
    # the wait holds back neither Last.fm's other requests nor its throttler
    assert client.throttler.cooldown_remaining == 0
    assert await client.get_user_top_artists("someone") == []
    assert len(rig.provider.requests) == 1


async def test_switched_off_goes_direct(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a proxy address a shared lookup goes directly, with the app's key."""
    monkeypatch.delenv(PROXY_URL_ENV, raising=False)
    provider = FakeProvider()
    async with TestServer(provider.app) as provider_server:
        route = dataclasses.replace(LASTFM_ROUTE, hosts=make_route(provider_server).hosts)
        monkeypatch.setattr(routes, "ROUTES", (route,))
        async with full_mass_context(tmp_path) as mass:
            client = _new_client(mass.http_session, provider_server.make_url("/2.0/"))
            assert await client.get_chart_top_artists() == []
    [seen] = provider.requests
    assert (
        seen.raw_path == f"/2.0/?limit=10&method=chart.getTopArtists&api_key={APP_KEY}&format=json"
    )


def _make_client(rig: Rig, api_key: str | None = None) -> LastFMAPIClient:
    """
    Return a Last.fm client that sends its requests through the rig's shared http session.

    :param rig: The rig whose shared http session to use.
    :param api_key: The user's own Last.fm key, None for the app's.
    """
    return _new_client(rig.mass.http_session, rig.url("/2.0/"), api_key)


def _new_client(
    session: ClientSession, base_url: URL, api_key: str | None = None
) -> LastFMAPIClient:
    """
    Return a Last.fm client on a session and base URL, with a throttler of its own.

    :param session: The http session to send the requests with.
    :param base_url: Last.fm's API address.
    :param api_key: The user's own Last.fm key, None for the app's.
    """
    provider = MagicMock()
    provider.config.get_value.return_value = api_key
    provider.mass.http_session = session
    client = LastFMAPIClient(provider)
    client.BASE_URL = str(base_url)
    # its own throttler, so a cooldown does not reach other tests
    client.throttler = ThrottlerManager(rate_limit=100, period=1)
    return client
