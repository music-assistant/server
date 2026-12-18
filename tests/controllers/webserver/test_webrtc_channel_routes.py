"""Tests for dynamic routes that remote access clients may open as a WebRTC channel."""

from __future__ import annotations

import pytest
from aiohttp import web

from music_assistant.controllers.webserver.controller import WebserverController


async def _handler(_request: web.Request) -> web.Response:
    return web.Response()


def _route_keys(webserver: WebserverController) -> set[str]:
    """Return the dynamic routes the underlying HTTP server holds."""
    assert webserver._server._dynamic_routes is not None
    return set(webserver._server._dynamic_routes)


async def test_a_channel_route_is_found_without_remote_access(
    webserver: WebserverController,
) -> None:
    """The registration lives on the webserver, so a gateway started later still finds it."""
    assert webserver.remote_access.gateway is None
    webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    assert webserver.get_webrtc_channel_route("viz") == "/viz"
    assert "GET./viz" in _route_keys(webserver)
    # a route without a channel name is not reachable over remote access
    webserver.register_dynamic_route("/plain", _handler, "GET")
    assert webserver.get_webrtc_channel_route("plain") is None


async def test_a_duplicate_channel_name_registers_nothing(
    webserver: WebserverController,
) -> None:
    """A second registration under a taken name is refused before its route is added."""
    webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    with pytest.raises(RuntimeError):
        webserver.register_dynamic_route("/other", _handler, "GET", webrtc_channel="viz")

    assert "GET./other" not in _route_keys(webserver)
    assert webserver.get_webrtc_channel_route("viz") == "/viz"


async def test_a_taken_route_leaves_no_channel_behind(webserver: WebserverController) -> None:
    """A channel name is only recorded once its route registered."""
    webserver.register_dynamic_route("/viz", _handler, "GET")

    with pytest.raises(RuntimeError):
        webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    assert webserver.get_webrtc_channel_route("viz") is None


@pytest.mark.parametrize(
    ("path", "method", "name"),
    [
        ("/viz/*", "GET", "viz"),
        ("/viz", "POST", "viz"),
        ("/viz", "GET", "viz:1"),
        ("/viz", "GET", ""),
    ],
)
async def test_an_unroutable_channel_registration_is_refused(
    webserver: WebserverController, path: str, method: str, name: str
) -> None:
    """Only a fixed GET route under a name without a colon can back a channel."""
    with pytest.raises(ValueError):
        webserver.register_dynamic_route(path, _handler, method, webrtc_channel=name)

    assert _route_keys(webserver) == set()
    assert webserver._webrtc_channel_routes == {}


@pytest.mark.parametrize("removed_by", ["callback", "unregister"])
async def test_removing_a_route_removes_its_channel(
    webserver: WebserverController, removed_by: str
) -> None:
    """Both ways of removing the route also drop its channel name, so it can be registered again."""
    remove = webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    if removed_by == "callback":
        remove()
    else:
        webserver.unregister_dynamic_route("/viz", "GET")

    assert webserver.get_webrtc_channel_route("viz") is None
    assert "GET./viz" not in _route_keys(webserver)
    webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")
    assert webserver.get_webrtc_channel_route("viz") == "/viz"
