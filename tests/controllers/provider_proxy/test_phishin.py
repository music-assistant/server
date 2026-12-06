"""Phish.in's API requests through the provider proxy, as the Phish.in provider sends them."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError

from music_assistant.controllers.provider_proxy import routes
from music_assistant.providers.phishin import SUPPORTED_FEATURES, helpers
from music_assistant.providers.phishin.provider import PhishInProvider

from .conftest import BUDGET_429, Answer

if TYPE_CHECKING:
    import aiohttp

    from .conftest import Rig

PHISHIN_ROUTE = next(route for route in routes.ROUTES if route.key == "phishin")
SEARCH_QUERY = "audio_status=complete_or_partial"


@pytest.fixture
async def phishin(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the Phish.in route, and Phish.in's API at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(PHISHIN_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    monkeypatch.setattr(helpers, "API_BASE_URL", str(rig.url("/api/v2")))
    return rig


async def test_search_goes_through_the_proxy(phishin: Rig) -> None:
    """The proxy answers a search."""
    rig = phishin
    await _make_provider(rig.mass.http_session).search("Tweezer", [MediaType.TRACK])
    [seen] = rig.proxy.requests
    assert seen.raw_path == f"/v1/phishin/api/v2/search/Tweezer?{SEARCH_QUERY}"
    assert rig.provider.requests == []


@pytest.mark.parametrize(
    ("term", "raw_path"),
    [
        ("Wilson / Tweezer", "/api/v2/search/Wilson%20%2F%20Tweezer"),
        ("100% Phish", "/api/v2/search/100%25%20Phish"),
    ],
)
async def test_search_with_an_encoded_character_goes_direct(
    phishin: Rig, term: str, raw_path: str
) -> None:
    """A search for a term with a "%" or "/" goes directly, and the route keeps its proxy."""
    rig = phishin
    provider = _make_provider(rig.mass.http_session)
    await provider.search(term, [MediaType.TRACK])
    [direct] = rig.provider.requests
    assert direct.raw_path == f"{raw_path}?{SEARCH_QUERY}"
    assert rig.proxy.requests == []
    assert rig.counters() == {}
    await provider.search("Tweezer", [MediaType.TRACK])
    assert len(rig.proxy.requests) == 1


async def test_random_show_goes_direct(phishin: Rig) -> None:
    """The random show of the browse folder, a different one on every call, goes directly."""
    rig = phishin
    await _make_provider(rig.mass.http_session).browse("phishin://random")
    [direct] = rig.provider.requests
    assert direct.raw_path == "/api/v2/shows/random"
    assert rig.proxy.requests == []
    assert rig.counters() == {}


async def test_used_up_budget_sends_user_requests_directly(phishin: Rig) -> None:
    """A used-up budget sends a user's search directly, as it spends no key."""
    rig = phishin
    rig.proxy.answers.append(BUDGET_429)
    await _make_provider(rig.mass.http_session).search("Tweezer", [MediaType.TRACK])
    [direct] = rig.provider.requests
    assert direct.raw_path == f"/api/v2/search/Tweezer?{SEARCH_QUERY}"
    assert rig.counters() == {"fallback_budget": 1}


async def test_relayed_not_found_raises_media_not_found(phishin: Rig) -> None:
    """A 404 that Phish.in answers through the proxy raises MediaNotFoundError, as a direct one."""
    rig = phishin
    rig.proxy.answers.append(Answer(404, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}))
    with pytest.raises(MediaNotFoundError):
        await _make_provider(rig.mass.http_session).search("Tweezer", [MediaType.TRACK])
    assert rig.provider.requests == []


def _make_provider(http_session: aiohttp.ClientSession) -> PhishInProvider:
    """
    Return a Phish.in provider that sends its requests through a shared http session.

    :param http_session: The shared http session.
    """
    mass = MagicMock()
    mass.http_session = http_session
    manifest = MagicMock()
    manifest.domain = "phishin"
    config = MagicMock()
    config.instance_id = "phishin--test"
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == "log_level" else default
    )
    return PhishInProvider(mass, manifest, config, SUPPORTED_FEATURES)
