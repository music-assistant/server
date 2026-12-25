"""RadioBrowser's directory lookups through the provider proxy."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.test_utils import TestServer
from radios import RadioBrowser

from music_assistant.controllers.provider_proxy import routes
from music_assistant.controllers.provider_proxy.constants import PROXY_TIMEOUT, PROXY_URL_ENV
from music_assistant.controllers.provider_proxy.controller import ProxyBudgetUsedUpError
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.providers.radiobrowser import SUPPORTED_FEATURES, RadioBrowserProvider
from music_assistant.testing import full_mass_context

from .conftest import BUDGET_429, DIRECT_BODY, FakeProvider

if TYPE_CHECKING:
    import pathlib

    from .conftest import Rig

RADIOBROWSER_ROUTE = next(route for route in routes.ROUTES if route.key == "radiobrowser")
SEARCH_PATH = "/json/stations/search?name=radio+1&limit=10"


@pytest.fixture
async def radiobrowser(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the RadioBrowser route at its provider."""
    await rig.register()
    rig.route = _route_at(rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    return rig


async def test_used_up_budget_sends_user_lookups_direct(radiobrowser: Rig) -> None:
    """A user lookup goes directly once the budget is used up: its direct call spends no key."""
    rig = radiobrowser
    rig.proxy.answers.append(BUDGET_429)
    assert await rig.get_json(SEARCH_PATH) == DIRECT_BODY
    assert rig.counters() == {"fallback_budget": 1}
    # background work still waits
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json(SEARCH_PATH)
    assert len(rig.proxy.requests) == 1
    assert len(rig.provider.requests) == 1


@pytest.mark.parametrize("active", [True, False])
async def test_timeout_leaves_room_for_proxy_and_direct_call(
    monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    """While the proxy is active, the timeout covers the proxy's own and the library's after it."""
    mass = MagicMock()
    mass.provider_proxy.active = active
    manifest = MagicMock()
    manifest.domain = "radiobrowser"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    provider = RadioBrowserProvider(mass, manifest, config, SUPPORTED_FEATURES)
    monkeypatch.setattr(RadioBrowser, "stats", AsyncMock())
    await provider.handle_async_init()
    assert PROXY_TIMEOUT.total is not None
    if active:
        expected = PROXY_TIMEOUT.total + RadioBrowser.request_timeout
        assert provider.radios.request_timeout >= expected
    else:
        assert provider.radios.request_timeout == RadioBrowser.request_timeout


async def test_switched_off_sends_lookups_direct(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a proxy address a RadioBrowser lookup goes directly."""
    monkeypatch.delenv(PROXY_URL_ENV, raising=False)
    provider = FakeProvider()
    async with TestServer(provider.app) as provider_server:
        host = provider_server.make_url("/").host_port_subcomponent
        assert host is not None
        monkeypatch.setattr(routes, "ROUTES", (_route_at(frozenset({host})),))
        async with full_mass_context(tmp_path) as mass:
            async with mass.http_session.get(provider_server.make_url(SEARCH_PATH)) as resp:
                assert await resp.json() == DIRECT_BODY
            assert await mass.provider_proxy.get_diagnostics() == {"active": False}
    assert len(provider.requests) == 1


def _route_at(hosts: frozenset[str]) -> routes.Route:
    """Return the RadioBrowser route at the given hosts instead of the mirrors."""
    return dataclasses.replace(RADIOBROWSER_ROUTE, hosts=hosts, subdomains_of=frozenset())
