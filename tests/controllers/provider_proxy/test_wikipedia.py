"""Wikipedia's and Wikidata's lookups through the provider proxy, as the Wikipedia provider sends them."""

from __future__ import annotations

import dataclasses
import socket
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp.abc import AbstractResolver, ResolveResult
from music_assistant_models.errors import RetriesExhausted

from music_assistant.controllers.provider_proxy import routes
from music_assistant.providers import wikipedia
from music_assistant.providers.wikipedia import SUPPORTED_FEATURES, WikipediaMetadataProvider

from .conftest import BUDGET_429, Answer

if TYPE_CHECKING:
    from .conftest import ManualClock, Rig

WIKIPEDIA_ROUTE = next(route for route in routes.ROUTES if route.key == "wikipedia")
WIKIDATA_ROUTE = next(route for route in routes.ROUTES if route.key == "wikidata")
# the proxy's own refusal, such as of a language it does not serve, carries no X-Cache header
SHARED_404 = Answer(404, {}, {"statusCode": 404, "message": "Not Found"})
BIO_QUERY = (
    "action=query&prop=extracts&exintro=true&explaintext=true&redirects=1"
    "&titles=Guns+N'+Roses&format=json"
)


def _bio(text: str) -> dict[str, Any]:
    """Return Wikipedia's answer with the lead of one article."""
    return {"query": {"pages": {"1": {"title": "Guns N' Roses", "extract": text}}}}


class _LoopbackResolver(AbstractResolver):
    """Resolve the fake Wikimedia hosts to the fake provider."""

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> list[ResolveResult]:
        """Return the loopback address for any host."""
        return [
            ResolveResult(
                hostname=host, host="127.0.0.1", port=port, family=family, proto=0, flags=0
            )
        ]

    async def close(self) -> None:
        """Hold nothing to close."""


@pytest.fixture
async def wikimedia(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the Wikimedia routes, and Wikimedia at its provider."""
    await rig.register()
    port = rig.provider_server.port
    rig.route = dataclasses.replace(
        WIKIPEDIA_ROUTE,
        subdomains_of=frozenset(),
        hosts=frozenset({f"en.wikipedia.test:{port}", f"no.wikipedia.test:{port}"}),
    )
    wikidata_route = dataclasses.replace(
        WIKIDATA_ROUTE, hosts=frozenset({f"www.wikidata.test:{port}"})
    )
    monkeypatch.setattr(routes, "ROUTES", (rig.route, wikidata_route))
    monkeypatch.setattr(
        wikipedia, "WIKIPEDIA_API_URL", f"http://{{edition}}.wikipedia.test:{port}/w/api.php"
    )
    monkeypatch.setattr(wikipedia, "WIKIDATA_API_URL", f"http://www.wikidata.test:{port}/w/api.php")
    # the fake hosts resolve to the fake provider
    await rig.mass.http_session.close()
    rig.mass._http_session = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=1, resolver=_LoopbackResolver()),
        middlewares=rig.controller.session_middlewares,
    )
    await rig.mass.cache._setup_database()
    return rig


async def test_biography_goes_through_the_proxy(wikimedia: Rig) -> None:
    """The proxy answers the lead of an article, at the path of its edition."""
    rig = wikimedia
    rig.proxy.default_answer = Answer(body=_bio("From the proxy"))
    provider = await _make_provider(rig)
    assert await provider._fetch_bio("no", "Guns N' Roses") == "From the proxy"
    [seen] = rig.proxy.requests
    assert seen.raw_path == f"/v1/wikipedia/no/w/api.php?{BIO_QUERY}"
    assert rig.provider.requests == []


async def test_sitelinks_go_through_the_proxy(wikimedia: Rig) -> None:
    """The proxy answers the article titles of a Wikidata entity."""
    rig = wikimedia
    sitelinks = {"enwiki": {"title": "Nirvana (band)"}, "nowiki": {"title": "Nirvana (band)"}}
    rig.proxy.default_answer = Answer(body={"entities": {"Q11649": {"sitelinks": sitelinks}}})
    provider = await _make_provider(rig)
    titles = await provider._wikidata_sitelinks("Q11649", ("en", "no"))
    assert titles == {"en": "Nirvana (band)", "no": "Nirvana (band)"}
    [seen] = rig.proxy.requests
    assert seen.raw_path == (
        "/v1/wikidata/w/api.php"
        "?action=wbgetentities&ids=Q11649&props=sitelinks&sitefilter=enwiki%7Cnowiki&format=json"
    )
    assert rig.provider.requests == []


async def test_refusal_of_the_proxy_is_no_missing_article(wikimedia: Rig) -> None:
    """The proxy's own 404 sends the lookup directly, and is never read as a missing article."""
    rig = wikimedia
    rig.proxy.answers.append(SHARED_404)
    rig.provider.body = _bio("From Wikipedia")
    provider = await _make_provider(rig)
    assert await provider._fetch_bio("en", "Guns N' Roses") == "From Wikipedia"
    [direct] = rig.provider.requests
    assert direct.raw_path == f"/w/api.php?{BIO_QUERY}"
    assert rig.counters() == {"fallback_not_served": 1}


async def test_used_up_budget_holds_back_the_lookup(wikimedia: Rig, clock: ManualClock) -> None:
    """
    A used-up budget holds back a user's lookup, which caches no missing article.

    Its direct call would spend the limit all installs share by their User-Agent.
    """
    rig = wikimedia
    rig.proxy.answers.append(BUDGET_429)
    rig.proxy.default_answer = Answer(body=_bio("From the proxy"))
    provider = await _make_provider(rig)
    with pytest.raises(RetriesExhausted):
        await provider._fetch_bio("en", "Guns N' Roses")
    assert rig.provider.requests == []
    clock.now += 121
    assert await provider._fetch_bio("en", "Guns N' Roses") == "From the proxy"
    assert rig.counters() == {"budget_limited": 1, "miss": 1}


async def _make_provider(rig: Rig) -> WikipediaMetadataProvider:
    """Return a Wikipedia provider that sends its requests through the rig's shared session."""
    mass = MagicMock(
        cache=rig.mass.cache, create_task=rig.mass.create_task, http_session=rig.mass.http_session
    )
    manifest = MagicMock(domain="wikipedia")
    config = MagicMock(instance_id="wikipedia")
    config.get_value.return_value = "GLOBAL"
    provider = WikipediaMetadataProvider(mass, manifest, config, SUPPORTED_FEATURES)
    await provider.handle_async_init()
    return provider
