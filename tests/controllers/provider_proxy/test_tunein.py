"""TuneIn's searches and station details through the provider proxy, as the provider sends them."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import BrowseFolder

from music_assistant.controllers.provider_proxy import routes
from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.providers.tunein import SUPPORTED_FEATURES, TuneInProvider
from tests.common import use_real_create_task

from .conftest import BUDGET_429, Answer

if TYPE_CHECKING:
    import aiohttp

    from .conftest import Rig

TUNEIN_ROUTE = next(route for route in routes.ROUTES if route.key == "tunein")
# the parameters the provider adds to each of its requests
SHARED_QUERY = "formats=ogg,aac,wma,mp3,hls&partnerId=1&render=json"
STATION = "s34682"
SEARCH_BODY = {
    "head": {"title": "Search Results: jazz", "status": "200"},
    "body": [
        {
            "element": "outline",
            "type": "audio",
            "text": "Jazz24 (Seattle, US)",
            "URL": f"http://opml.radiotime.com/Tune.ashx?id={STATION}",
            "preset_id": STATION,
        }
    ],
}
DESCRIBE_BODY = {
    "head": {"status": "200"},
    "body": [
        {
            "element": "outline",
            "text": "Listing",
            "key": "listing",
            "children": [{"element": "station", "preset_id": STATION, "name": "Jazz24"}],
        }
    ],
}
STREAM_URL = "https://live.example.org/jazz24.aac"
TUNE_BODY = {
    "head": {"status": "200"},
    "body": [{"element": "audio", "url": STREAM_URL, "media_type": "aac", "bitrate": 128}],
}


@pytest.fixture
async def tunein(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the TuneIn route, and TuneIn's API at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(TUNEIN_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    monkeypatch.setattr("music_assistant.providers.tunein.API_URL", str(rig.url("")))
    return rig


async def test_search_goes_through_the_proxy(tunein: Rig) -> None:
    """The proxy answers a search, which carries the user's language there."""
    rig = tunein
    rig.proxy.answers.append(Answer(body=SEARCH_BODY))
    provider = await _make_provider(rig.mass.http_session)
    result = await provider.search("jazz", [MediaType.RADIO])
    assert [radio.name for radio in result.radio] == ["Jazz24"]
    [seen] = rig.proxy.requests
    assert seen.raw_path == f"/v1/tunein/Search.ashx?query=jazz&{SHARED_QUERY}"
    assert seen.headers["Accept-Language"] == "en-US, en;q=0.9, *;q=0.5"
    assert rig.provider.requests == []


async def test_station_details_go_through_the_proxy(tunein: Rig) -> None:
    """The proxy answers the details of a station; its streams come from TuneIn directly."""
    rig = tunein
    rig.proxy.answers.append(Answer(body=DESCRIBE_BODY))
    rig.provider.body = TUNE_BODY
    radio = await (await _make_provider(rig.mass.http_session)).get_radio(STATION)
    assert radio.name == "Jazz24"
    assert [mapping.details for mapping in radio.provider_mappings] == [STREAM_URL]
    [seen] = rig.proxy.requests
    assert seen.raw_path == (
        f"/v1/tunein/Describe.ashx?c=composite&detail=listing&id={STATION}&{SHARED_QUERY}"
    )
    [direct] = rig.provider.requests
    assert direct.raw_path == f"/Tune.ashx?id={STATION}&{SHARED_QUERY}"


async def test_local_radio_goes_direct(tunein: Rig) -> None:
    """The root menu and its local stations, which TuneIn picks by the caller's address, go direct."""
    rig = tunein
    local_url = rig.url("/Browse.ashx?c=local&formats=ogg,aac,wma,mp3,hls&partnerId=1")
    rig.provider.body = {
        "head": {"status": "200"},
        "body": [{"type": "link", "text": "Local Radio", "URL": str(local_url), "key": "local"}],
    }
    provider = await _make_provider(rig.mass.http_session)
    [local_radio] = await provider.browse("tunein--test://")
    assert isinstance(local_radio, BrowseFolder)
    await provider.browse(local_radio.path)
    assert [seen.raw_path for seen in rig.provider.requests] == [
        f"/Browse.ashx?{SHARED_QUERY}",
        "/Browse.ashx?c=local&formats=ogg,aac,wma,mp3,hls&partnerId=1&render=json",
    ]
    assert rig.proxy.requests == []


async def test_used_up_budget_sends_user_searches_directly(tunein: Rig) -> None:
    """A used-up budget sends a user's search directly, as it spends no key."""
    rig = tunein
    rig.proxy.answers.append(BUDGET_429)
    rig.provider.body = SEARCH_BODY
    result = await (await _make_provider(rig.mass.http_session)).search("jazz", [MediaType.RADIO])
    assert [radio.name for radio in result.radio] == ["Jazz24"]
    [direct] = rig.provider.requests
    assert direct.raw_path == f"/Search.ashx?query=jazz&{SHARED_QUERY}"
    assert rig.counters() == {"fallback_budget": 1}


async def _make_provider(http_session: aiohttp.ClientSession) -> TuneInProvider:
    """
    Return a TuneIn provider that sends its requests through a shared http session.

    Every lookup misses the cache.

    :param http_session: The shared http session.
    """
    mass = MagicMock()
    mass.http_session = http_session
    mass.metadata.locale = "en_US"
    mass.config.get.return_value = {"username": "someone"}
    mass.config.decrypt_string.side_effect = lambda value: value
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    use_real_create_task(mass)
    manifest = MagicMock()
    manifest.domain = "tunein"
    config = MagicMock()
    config.instance_id = "tunein--test"
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == "log_level" else default
    )
    provider = TuneInProvider(mass, manifest, config, SUPPORTED_FEATURES)
    await provider.handle_async_init()
    # its own pace of one request every two seconds would slow the test down
    provider._throttler = Throttler(rate_limit=100, period=1)
    return provider
