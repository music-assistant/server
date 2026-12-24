"""The switch: an inactive proxy does nothing, an active one with an empty table routes nothing."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestServer

from music_assistant.controllers.provider_proxy import constants, routes
from music_assistant.controllers.provider_proxy import controller as controller_module
from music_assistant.controllers.provider_proxy.constants import PROXY_URL_ENV
from music_assistant.testing import full_mass_context

from .conftest import DIRECT_BODY, FakeProvider, FakeProxy, make_route

if TYPE_CHECKING:
    import pathlib


@pytest.fixture(scope="module")
def default_address_for_shared_fixtures() -> str:
    """Return the default address as a fixture shared by a whole module finds it."""
    address: str = vars(controller_module)["PROXY_BASE_URL"]
    return address


async def test_inactive_is_inert(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a proxy address the sessions get no middleware and nothing is stored."""
    monkeypatch.delenv(PROXY_URL_ENV, raising=False)
    provider = FakeProvider()
    async with TestServer(provider.app) as provider_server:
        # even a route for the provider leaves its requests alone
        monkeypatch.setattr(routes, "ROUTES", (make_route(provider_server),))
        async with full_mass_context(tmp_path) as mass:
            assert mass.http_session._middlewares == ()
            assert mass.http_session_no_ssl._middlewares == ()
            async with mass.http_session.get(provider_server.make_url("/api/get")) as resp:
                assert await resp.json() == DIRECT_BODY
            assert mass.config.get("core/provider_proxy") is None
            assert not [task_id for task_id in mass._tracked_timers if "provider_proxy" in task_id]
            assert await mass.provider_proxy.get_diagnostics() == {"active": False}
    settings = json.loads((tmp_path / "data" / "settings.json").read_text())
    assert "provider_proxy" not in settings["core"]


async def test_active_with_empty_table_routes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a proxy address but no routes, every request goes directly and no key is made."""
    proxy, provider = FakeProxy(), FakeProvider()
    async with TestServer(proxy.app) as proxy_server, TestServer(provider.app) as provider_server:
        monkeypatch.setenv(PROXY_URL_ENV, str(proxy_server.make_url("/")))
        monkeypatch.setattr(routes, "ROUTES", ())
        async with full_mass_context(tmp_path) as mass:
            middlewares = mass.provider_proxy.session_middlewares
            assert middlewares
            assert mass.http_session._middlewares == middlewares
            assert mass.http_session_no_ssl._middlewares == middlewares
            for session in (mass.http_session, mass.http_session_no_ssl):
                async with session.get(provider_server.make_url("/api/get")) as resp:
                    assert await resp.json() == DIRECT_BODY
            assert mass.config.get("core/provider_proxy") is None
            diagnostics = await mass.provider_proxy.get_diagnostics()
            assert diagnostics["active"] is True
            assert diagnostics["registered"] is False
            assert diagnostics["routes"] == {}
    assert proxy.registrations == []
    assert proxy.token_requests == []
    assert proxy.requests == []
    assert len(provider.requests) == 2


def test_shipped_address_is_a_bare_https_origin() -> None:
    """The shipped address is empty (off), or https and a host with nothing after it."""
    address: str = constants.PROXY_BASE_URL
    if not address:
        return
    parts = urlsplit(address)
    assert parts.scheme == "https"
    assert parts.hostname
    assert address == f"https://{parts.netloc}"


async def test_default_address_switches_the_proxy_on(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an address in PROXY_BASE_URL and no environment variable the proxy is active."""
    proxy = FakeProxy()
    async with TestServer(proxy.app) as proxy_server:
        monkeypatch.delenv(PROXY_URL_ENV, raising=False)
        monkeypatch.setattr(controller_module, "PROXY_BASE_URL", str(proxy_server.make_url("/")))
        monkeypatch.setattr(routes, "ROUTES", ())
        async with full_mass_context(tmp_path) as mass:
            diagnostics = await mass.provider_proxy.get_diagnostics()
            assert diagnostics["active"] is True
            assert diagnostics["default_address"] is True


def test_hosted_proxy_is_off_for_shared_fixtures(default_address_for_shared_fixtures: str) -> None:
    """A server that a module or class shares, made before its first test, gets no address."""
    assert default_address_for_shared_fixtures == ""
