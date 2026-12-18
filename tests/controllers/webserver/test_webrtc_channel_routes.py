"""Tests for dynamic routes that remote access clients may open as a WebRTC channel."""

from __future__ import annotations

import logging

import pytest
from aiohttp import web
from music_assistant_models.auth import User, UserRole

from music_assistant.controllers.streams.live_announcements import LiveAnnouncementManager
from music_assistant.controllers.webserver.controller import WebserverController

from .conftest import _create_ws_client

_SESSION = "webrtc-session"
_USER = User(user_id="user", username="user", role=UserRole.USER)


@pytest.fixture
def signed_in(webserver: WebserverController) -> None:
    """Sign in the API channel of the WebRTC session the tests open channels on."""
    _create_ws_client(webserver, user=_USER, webrtc_session_id=_SESSION)


async def _handler(_request: web.Request) -> web.Response:
    return web.Response()


def _route_keys(webserver: WebserverController) -> set[str]:
    """Return the dynamic routes the underlying HTTP server holds."""
    assert webserver._server._dynamic_routes is not None
    return set(webserver._server._dynamic_routes)


@pytest.mark.usefixtures("signed_in")
async def test_a_channel_route_is_found_on_the_webserver(
    webserver: WebserverController,
) -> None:
    """The registration lives on the webserver, so a gateway started later still finds it."""
    webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    assert webserver.get_webrtc_channel_route(_SESSION, "viz") == "/viz"
    assert not webserver.is_fixed_webrtc_label("viz")
    assert "GET./viz" in _route_keys(webserver)
    # a route without a channel name is not reachable over remote access
    webserver.register_dynamic_route("/plain", _handler, "GET")
    assert webserver.get_webrtc_channel_route(_SESSION, "plain") is None


@pytest.mark.usefixtures("signed_in")
async def test_a_duplicate_channel_name_registers_nothing(
    webserver: WebserverController,
) -> None:
    """A second registration under a taken name is refused before its route is added."""
    webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    with pytest.raises(RuntimeError):
        webserver.register_dynamic_route("/other", _handler, "GET", webrtc_channel="viz")

    assert "GET./other" not in _route_keys(webserver)
    assert webserver.get_webrtc_channel_route(_SESSION, "viz") == "/viz"


@pytest.mark.usefixtures("signed_in")
async def test_a_taken_route_leaves_no_channel_behind(webserver: WebserverController) -> None:
    """A channel name is only recorded once its route registered."""
    webserver.register_dynamic_route("/viz", _handler, "GET")

    with pytest.raises(RuntimeError):
        webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    assert webserver.get_webrtc_channel_route(_SESSION, "viz") is None


@pytest.mark.parametrize(
    ("path", "method", "name"),
    [
        ("/viz/*", "GET", "viz"),
        ("/viz", "POST", "viz"),
        ("/viz", "*", "viz"),
        ("/viz", "GET", "viz:1"),
        ("/viz", "GET", ""),
    ],
)
async def test_an_unroutable_channel_registration_is_refused(
    webserver: WebserverController, path: str, method: str, name: str
) -> None:
    """Only a fixed GET route under a name without a colon can back a channel."""
    with pytest.raises(ValueError, match="WebRTC channel"):
        webserver.register_dynamic_route(path, _handler, method, webrtc_channel=name)

    assert _route_keys(webserver) == set()
    assert webserver._webrtc_channel_routes == {}


@pytest.mark.usefixtures("signed_in")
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

    assert webserver.get_webrtc_channel_route(_SESSION, "viz") is None
    assert "GET./viz" not in _route_keys(webserver)
    webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")
    assert webserver.get_webrtc_channel_route(_SESSION, "viz") == "/viz"


@pytest.mark.parametrize("session_id", [_SESSION, "other-session"])
async def test_a_session_that_has_not_signed_in_gets_no_channel_route(
    webserver: WebserverController, session_id: str
) -> None:
    """A WebRTC session must sign in on its API channel before it may open a route."""
    _create_ws_client(webserver, user=None, webrtc_session_id=_SESSION)
    webserver.register_dynamic_route("/viz", _handler, "GET", webrtc_channel="viz")

    assert webserver.get_webrtc_channel_route(session_id, "viz") is None


@pytest.mark.parametrize("name", [None, "ma-api", "sendspin", "http_proxy"])
async def test_fixed_label_requires_a_non_reserved_name(
    webserver: WebserverController, name: str | None
) -> None:
    """A fixed label must not shadow an existing transport channel."""
    with pytest.raises(ValueError, match="fixed WebRTC channel"):
        webserver.register_dynamic_route(
            "/clip", _handler, "GET", webrtc_channel=name, fixed_webrtc_label=True
        )
    assert not _route_keys(webserver)


@pytest.mark.usefixtures("signed_in")
async def test_live_announcements_own_their_webrtc_channel(
    webserver: WebserverController,
) -> None:
    """The live announcement route registers the channel deployed clients open, through reloads."""
    manager = LiveAnnouncementManager(webserver.mass, logging.getLogger("test.live_announcements"))

    for _reload in range(2):
        manager.setup()
        assert webserver.is_fixed_webrtc_label("live_announcement")
        assert webserver.get_webrtc_channel_route(_SESSION, "live_announcement") == (
            "/live_announcement"
        )
        await manager.close()
        assert not webserver.is_fixed_webrtc_label("live_announcement")
        assert webserver.get_webrtc_channel_route(_SESSION, "live_announcement") is None
        assert "GET./live_announcement" not in _route_keys(webserver)
