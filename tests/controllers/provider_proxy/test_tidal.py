"""Tidal's catalog requests through the provider proxy, as Tidal's API client sends them."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from music_assistant_models.errors import MediaNotFoundError, RetriesExhausted

from music_assistant.controllers.provider_proxy import routes
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    ThrottlerManager,
    request_priority,
)
from music_assistant.providers.tidal import api_client
from music_assistant.providers.tidal.api_client import TidalAPIClient
from music_assistant.providers.tidal.media import TidalMediaManager

from .conftest import BUDGET_429, DIRECT_BODY, PROXIED_BODY, Answer

if TYPE_CHECKING:
    from .conftest import Rig

TIDAL_ROUTE = next(route for route in routes.ROUTES if route.key == "tidal")
USER_TOKEN = "user-token"
COLLECTION = "userCollectionTracks/me/relationships/items"
# an album as Tidal's official API answers it
ALBUM_FIXTURE = Path(__file__).parents[2] / "providers" / "tidal" / "fixtures" / "v2" / "album.json"


@pytest.fixture
async def tidal(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the Tidal route, and Tidal's official API at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(TIDAL_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    monkeypatch.setattr(api_client, "OPEN_API_URL", str(rig.url("/v2")))
    # the official API answers JSON:API documents
    rig.proxy.default_answer = Answer(body={"data": PROXIED_BODY})
    rig.provider.body = {"data": DIRECT_BODY}
    return rig


async def test_catalog_request_leaves_out_the_login(tidal: Rig) -> None:
    """The proxy answers a catalog request of MA's own app, and never sees the user's login."""
    rig = tidal
    doc = await _make_client(rig).get_jsonapi("albums/1", include=["artists", "genres"])
    assert doc.data == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert seen.raw_path == "/v1/tidal/v2/albums/1?include=artists,genres&countryCode=NL"
    assert seen.headers["Authorization"] == "Bearer token-1"
    assert seen.headers["Accept"] == "application/vnd.api+json"
    assert not any(USER_TOKEN in value for value in seen.headers.values())
    assert rig.provider.requests == []


async def test_collection_request_goes_direct(tidal: Rig) -> None:
    """A read of the account's collection goes directly, with the user's login."""
    rig = tidal
    assert (await _make_client(rig).get_jsonapi(COLLECTION)).data == DIRECT_BODY
    assert rig.proxy.requests == []
    assert rig.provider.requests[0].headers["Authorization"] == f"Bearer {USER_TOKEN}"


async def test_request_without_a_country_goes_direct(tidal: Rig) -> None:
    """A catalog request while the account's country is unknown goes directly."""
    rig = tidal
    assert (await _make_client(rig, country=None).get_jsonapi("albums/1")).data == DIRECT_BODY
    assert rig.proxy.requests == []
    [seen] = rig.provider.requests
    assert seen.raw_path == "/v2/albums/1"
    assert seen.headers["Authorization"] == f"Bearer {USER_TOKEN}"


async def test_relayed_not_found_names_the_endpoint(tidal: Rig) -> None:
    """A relayed 404 is an item Tidal does not have, named without the proxy's address."""
    rig = tidal
    rig.proxy.answers.append(Answer(404, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}))
    with pytest.raises(MediaNotFoundError) as err:
        await _make_client(rig).get_jsonapi("albums/1")
    assert str(err.value) == "Item not found: albums/1"
    assert rig.provider.requests == []


async def test_used_up_budget_holds_back_user_requests(tidal: Rig) -> None:
    """A user request waits out a used-up budget too: its direct call spends MA's app quota."""
    rig = tidal
    client = _make_client(rig)
    rig.proxy.default_answer = BUDGET_429
    with pytest.raises(RetriesExhausted) as err:
        await client.get_jsonapi("artists/1")
    assert err.value.translation_key == "rate_limited_minutes"
    assert err.value.translation_args == [2]
    # a failing proxy sends nothing directly during the wait either
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    with pytest.raises(RetriesExhausted):
        await client.get_jsonapi("artists/1/relationships/albums")
    # nor does background work, which is refused without a request
    with request_priority(RequestPriority.LOW), pytest.raises(RetriesExhausted):
        await client.get_jsonapi("albums/1")
    assert rig.provider.requests == []
    assert rig.counters() == {"budget_limited": 3}
    # the wait holds back neither the client's throttler nor the account's collection
    assert client.throttler.cooldown_remaining == 0
    assert (await client.get_jsonapi(COLLECTION)).data == DIRECT_BODY


async def test_switched_off_proxy_leaves_catalog_requests_direct(tidal: Rig) -> None:
    """While the proxy is switched off, a catalog request goes directly with the user's login."""
    rig = tidal
    # as without a proxy address: the shared session gets no middleware
    rig.controller._base_url = ""
    await rig.mass.http_session.close()
    rig.mass._http_session = aiohttp.ClientSession(middlewares=rig.controller.session_middlewares)
    assert (await _make_client(rig).get_jsonapi("albums/1")).data == DIRECT_BODY
    assert rig.proxy.requests == []
    assert rig.provider.requests[0].headers["Authorization"] == f"Bearer {USER_TOKEN}"


async def test_album_lookup_end_to_end(tidal: Rig) -> None:
    """An album the proxy answers reads as the same album as one Tidal answers directly."""
    rig = tidal
    body = json.loads(ALBUM_FIXTURE.read_text())
    rig.proxy.default_answer = Answer(body=body)
    rig.provider.body = body
    via_proxy = await _make_media(rig).get_album("58756127")
    direct = await _make_media(rig, country=None).get_album("58756127")
    assert via_proxy.name == "Lukas Graham (Blue Album)"
    assert via_proxy.version == "International Version"
    assert via_proxy.to_dict() == direct.to_dict()
    assert len(rig.proxy.requests) == len(rig.provider.requests) == 1


def _make_client(rig: Rig, country: str | None = "NL") -> TidalAPIClient:
    """
    Return Tidal's API client, sending its requests through the rig's shared http session.

    :param rig: The rig whose shared http session to use.
    :param country: The account's country, None while it is unknown.
    """
    provider = MagicMock()
    provider.domain = "tidal"
    provider.instance_id = "tidal--test"
    provider.auth.ensure_valid_token = AsyncMock(return_value=True)
    provider.auth.access_token = USER_TOKEN
    provider.auth.session_id = "session"
    provider.auth.country_code = country
    provider.mass.metadata.locale = "en_US"
    provider.mass.http_session = rig.mass.http_session
    client = TidalAPIClient(provider)
    # its own throttler, so a cooldown another test left on the shared one does not wait
    client.throttler = ThrottlerManager(rate_limit=100, period=1)
    provider.api = client
    return client


def _make_media(rig: Rig, country: str | None = "NL") -> TidalMediaManager:
    """
    Return Tidal's media manager, on an API client of the rig.

    :param rig: The rig whose shared http session to use.
    :param country: The account's country, None while it is unknown.
    """
    return TidalMediaManager(_make_client(rig, country).provider)
