"""Tests for binding a sendspin web player to the session it connected through."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.api import CommandMessage
from music_assistant_models.auth import User, UserRole

from music_assistant.constants import HASSIO_SUPERVISOR_IP, INGRESS_SERVER_PORT
from music_assistant.controllers.webserver import controller as webserver_controller
from music_assistant.controllers.webserver import websocket_client
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler

from .conftest import _create_ws_client, _gateway_request

if TYPE_CHECKING:
    from aiohttp import ClientWebSocketResponse

    from music_assistant.mass import MusicAssistant

# Party guests all authenticate as this one shared account, each with its own token.
_GUEST_USER = User(user_id="party_guest", username="party_guest", role=UserRole.GUEST)
# A Home Assistant user signed in through Ingress, from more than one browser.
_HA_USER = User(user_id="ha_user", username="ha_user", role=UserRole.USER)
_INGRESS_IP = "172.30.32.1"
_SENDSPIN_URL = "ws://127.0.0.1:8927/sendspin"
_SENDSPIN_URL_WITHOUT_CONTROLS = f"{_SENDSPIN_URL}?withhold_roles=controller"
# Socket addresses the webserver dials the Sendspin server from, one per forwarded connection.
_DIALED_FROM_A = ("127.0.0.1", 50001)
_DIALED_FROM_B = ("127.0.0.1", 50002)


@pytest.fixture
def sendspin_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the webserver see a running Sendspin server."""
    monkeypatch.setattr(
        WebserverController, "internal_sendspin_url", property(lambda _self: _SENDSPIN_URL)
    )


def test_web_player_is_bound_to_the_session_it_connected_through(
    webserver: WebserverController,
) -> None:
    """A guest's web player lands only on its own session, not on every guest sharing the account."""
    guest_a = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)
    guest_b = _create_ws_client(webserver, current_token="token-b", user=_GUEST_USER)

    with (
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
        ),
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(_DIALED_FROM_B), lambda client: client.matches_token("token-b")
        ),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_B, "player-b")

    assert guest_a._sendspin_player_id == "player-a"
    assert guest_b._sendspin_player_id == "player-b"


def test_web_player_reaches_every_session_sharing_a_token(
    webserver: WebserverController,
) -> None:
    """The tabs of one browser share a token, so each of them learns the web player."""
    tab_one = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)
    tab_two = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")

    assert tab_one._sendspin_player_id == "player-a"
    assert tab_two._sendspin_player_id == "player-a"


def test_unauthenticated_session_is_left_alone(webserver: WebserverController) -> None:
    """A client that never authenticated holds no token and is never stamped."""
    anonymous = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)
    anonymous._authenticated_user = None
    anonymous._current_token = None

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")

    assert anonymous._sendspin_player_id is None


def test_web_player_is_bound_to_the_webrtc_session_it_connected_through(
    webserver: WebserverController,
) -> None:
    """A player that connects over a WebRTC session lands on the API channel of that session."""
    gateway = _create_ws_client(
        webserver, current_token="token-a", user=_GUEST_USER, webrtc_session_id="session-a"
    )
    other_gateway = _create_ws_client(
        webserver, current_token="token-b", user=_GUEST_USER, webrtc_session_id="session-b"
    )

    with webserver.remote_access._forwarded_sendspin_connection(
        "session-a", _forwarded_ws(_DIALED_FROM_A)
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")

    assert gateway._sendspin_player_id == "player-a"
    assert other_gateway._sendspin_player_id is None


def test_connection_that_names_a_webrtc_session_is_not_bound_to_its_web_player(
    webserver: WebserverController,
) -> None:
    """Only the gateway's own connection for a WebRTC session gets the player of that session."""
    gateway = _create_ws_client(webserver, user=_GUEST_USER, webrtc_session_id="session-a")
    naming = _create_ws_client(
        webserver, user=_GUEST_USER, request=_request_naming_webrtc_session("session-a")
    )

    with webserver.remote_access._forwarded_sendspin_connection(
        "session-a", _forwarded_ws(_DIALED_FROM_A)
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
        webserver.bind_own_sendspin_player(naming)

    assert gateway._sendspin_player_id == "player-a"
    assert naming._sendspin_player_id is None


def test_web_player_is_bound_to_the_ingress_browser_it_connected_through(
    webserver: WebserverController,
) -> None:
    """Over Ingress the browser's key decides, not the Home Assistant user it signed in as."""
    browser_a = _create_ws_client(webserver, user=_HA_USER, request=_ingress_request("key-a"))
    browser_a_again = _create_ws_client(webserver, user=_HA_USER, request=_ingress_request("key-a"))
    browser_b = _create_ws_client(webserver, user=_HA_USER, request=_ingress_request("key-b"))

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A),
        lambda client: client.matches_ingress_client("ha-user", "key-a"),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")

    assert browser_a._sendspin_player_id == "player-a"
    assert browser_a_again._sendspin_player_id == "player-a"
    assert browser_b._sendspin_player_id is None


def test_ingress_client_key_of_another_user_is_not_matched(
    webserver: WebserverController,
) -> None:
    """The key of a browser only counts together with the Home Assistant user it signed in as."""
    other_user = _create_ws_client(
        webserver, user=_HA_USER, request=_ingress_request("key-a", ha_user_id="other-user")
    )

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A),
        lambda client: client.matches_ingress_client("ha-user", "key-a"),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")

    assert other_user._sendspin_player_id is None


def test_ingress_client_key_is_ignored_outside_ingress(webserver: WebserverController) -> None:
    """A connection that did not come through Ingress is not matched on a browser key."""
    request = make_mocked_request(
        "GET",
        "/ws?ingress_client_key=key-a",
        headers={"X-Remote-User-ID": "ha-user"},
        app=web.Application(),
    )
    direct = _create_ws_client(webserver, user=_HA_USER, request=request)

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A),
        lambda client: client.matches_ingress_client("ha-user", "key-a"),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")

    assert direct._sendspin_player_id is None


@pytest.mark.parametrize(
    "connected_from",
    [("127.0.0.1", 50009), ("192.168.1.50", _DIALED_FROM_A[1]), None],
    ids=["other_port", "other_host", "unknown"],
)
def test_player_that_did_not_come_over_a_forwarded_connection_is_not_bound(
    webserver: WebserverController, connected_from: tuple[str, int] | None
) -> None:
    """A player is bound only when it came in over a connection the webserver forwards."""
    session = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
    ):
        webserver.bind_forwarded_sendspin_player(connected_from, "player-a")

    assert session._sendspin_player_id is None


def test_player_is_not_bound_once_the_forwarded_connection_has_ended(
    webserver: WebserverController,
) -> None:
    """The address of a forwarded connection only counts for as long as that connection lasts."""
    session = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
    ):
        pass
    webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")

    assert session._sendspin_player_id is None


def test_player_is_bound_over_an_ipv6_forwarded_connection(
    webserver: WebserverController,
) -> None:
    """An IPv6 socket address, which holds more than a host and a port, is matched too."""
    session = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)
    other = _create_ws_client(webserver, current_token="token-b", user=_GUEST_USER)

    with (
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(("::1", 50001, 0, 0)), lambda client: client.matches_token("token-a")
        ),
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(("::1", 50002, 0, 0)), lambda client: client.matches_token("token-b")
        ),
    ):
        webserver.bind_forwarded_sendspin_player(("::1", 50001, 0, 0), "player-a")

    assert session._sendspin_player_id == "player-a"
    assert other._sendspin_player_id is None


def test_session_that_signs_in_after_its_web_player_connected_is_bound(
    webserver: WebserverController,
) -> None:
    """A session that signs in while its web player is connected gets that player, no other."""
    with (
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
        ),
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(_DIALED_FROM_B), lambda client: client.matches_token("token-b")
        ),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_B, "player-b")
        guest_b = _create_ws_client(webserver, current_token="token-b", user=_GUEST_USER)
        guest_c = _create_ws_client(webserver, current_token="token-c", user=_GUEST_USER)
        webserver.bind_own_sendspin_player(guest_b)
        webserver.bind_own_sendspin_player(guest_c)

    assert guest_b._sendspin_player_id == "player-b"
    assert guest_c._sendspin_player_id is None


def test_ingress_browser_that_connects_after_its_web_player_is_bound(
    webserver: WebserverController,
) -> None:
    """Over Ingress a later connection of the same browser gets its web player, no other browser."""
    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A),
        lambda client: client.matches_ingress_client("ha-user", "key-a"),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
        browser_a = _create_ws_client(webserver, user=_HA_USER, request=_ingress_request("key-a"))
        browser_b = _create_ws_client(webserver, user=_HA_USER, request=_ingress_request("key-b"))
        webserver.bind_own_sendspin_player(browser_a)
        webserver.bind_own_sendspin_player(browser_b)

    assert browser_a._sendspin_player_id == "player-a"
    assert browser_b._sendspin_player_id is None


def test_session_keeps_its_player_while_a_new_web_player_is_still_connecting(
    webserver: WebserverController,
) -> None:
    """A forwarded connection no player has connected over yet changes nothing for a session."""
    session = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)
    session.bind_sendspin_player("player-a")

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
    ):
        webserver.bind_own_sendspin_player(session)

    assert session._sendspin_player_id == "player-a"


def test_session_that_signs_in_after_its_web_player_left_is_not_bound(
    webserver: WebserverController,
) -> None:
    """A web player only counts for a later session for as long as its connection lasts."""
    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
    session = _create_ws_client(webserver, current_token="token-a", user=_GUEST_USER)
    webserver.bind_own_sendspin_player(session)

    assert session._sendspin_player_id is None


async def test_token_sign_in_binds_the_web_player_that_connected_before_it(
    webserver: WebserverController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An API connection gets the web player of the token it signs in with, each time it does."""
    session = _unsigned_session(webserver, monkeypatch, valid_tokens={"token-a", "token-b"})

    with (
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
        ),
        webserver.forwarded_sendspin_connection(
            _forwarded_ws(_DIALED_FROM_B), lambda client: client.matches_token("token-b")
        ),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_B, "player-b")
        await _sign_in(session, "token-a")
        bound_after_first_sign_in = session._sendspin_player_id
        await _sign_in(session, "token-b")

    assert bound_after_first_sign_in == "player-a"
    assert session._sendspin_player_id == "player-b"


async def test_failed_token_sign_in_binds_no_web_player(
    webserver: WebserverController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sign-in with a token the server does not accept gets no web player."""
    session = _unsigned_session(webserver, monkeypatch, valid_tokens=set())

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A), lambda client: client.matches_token("token-a")
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
        await _sign_in(session, "token-a")

    assert session._authenticated_user is None
    assert session._sendspin_player_id is None


async def test_ingress_sign_in_binds_the_web_player_that_connected_before_it(
    webserver: WebserverController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Ingress API connection gets the web player of its browser when it is signed in."""
    monkeypatch.setattr(websocket_client, "resolve_ingress_user", AsyncMock(return_value=_HA_USER))
    browser = WebsocketClientHandler(webserver, _ingress_request("key-a"))

    with webserver.forwarded_sendspin_connection(
        _forwarded_ws(_DIALED_FROM_A),
        lambda client: client.matches_ingress_client("ha-user", "key-a"),
    ):
        webserver.bind_forwarded_sendspin_player(_DIALED_FROM_A, "player-a")
        await browser._handle_ingress_auth()

    assert browser._sendspin_player_id == "player-a"


@pytest.mark.usefixtures("sendspin_server")
async def test_webrtc_session_url_resolves_the_session_user(
    webserver: WebserverController,
) -> None:
    """The WebRTC Sendspin URL is derived from the user signed in on that session's API channel."""
    _create_ws_client(webserver, user=_GUEST_USER, webrtc_session_id="session-a")
    _create_ws_client(webserver, user=_HA_USER, webrtc_session_id="session-b")

    assert (
        await webserver.internal_sendspin_url_for_webrtc_session("session-a")
        == _SENDSPIN_URL_WITHOUT_CONTROLS
    )
    assert await webserver.internal_sendspin_url_for_webrtc_session("session-b") == _SENDSPIN_URL


@pytest.mark.usefixtures("sendspin_server")
async def test_webrtc_session_gets_no_url_from_a_connection_that_names_it(
    webserver: WebserverController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the gateway's own connection for a WebRTC session tells who its user is."""
    monkeypatch.setattr(webserver_controller, "_WEBRTC_SENDSPIN_SIGN_IN_TIMEOUT", 0.25)
    # the session is live, but its own API connection is not there
    _gateway_request(webserver, "session-a")
    _create_ws_client(webserver, user=_HA_USER, request=_request_naming_webrtc_session("session-a"))

    assert await webserver.internal_sendspin_url_for_webrtc_session("session-a") is None


@pytest.mark.usefixtures("sendspin_server")
async def test_webrtc_session_url_waits_for_the_sign_in(webserver: WebserverController) -> None:
    """A session whose Sendspin channel opens first gets its URL once its API channel signs in."""
    url = asyncio.create_task(webserver.internal_sendspin_url_for_webrtc_session("session-a"))

    # neither the API channel connecting nor a sign-in on another session is enough
    api_channel = _create_ws_client(webserver, webrtc_session_id="session-a")
    _create_ws_client(webserver, user=_HA_USER, webrtc_session_id="session-b")
    await asyncio.sleep(0.25)
    assert not url.done()

    api_channel._authenticated_user = _GUEST_USER
    assert await url == _SENDSPIN_URL_WITHOUT_CONTROLS


@pytest.mark.usefixtures("sendspin_server")
async def test_webrtc_session_without_a_sign_in_gets_no_url(
    webserver: WebserverController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that does not sign in in time gets no Sendspin URL."""
    monkeypatch.setattr(webserver_controller, "_WEBRTC_SENDSPIN_SIGN_IN_TIMEOUT", 0.25)
    _create_ws_client(webserver, webrtc_session_id="session-a")

    assert await webserver.internal_sendspin_url_for_webrtc_session("session-a") is None


async def test_webrtc_session_gets_no_url_without_a_sendspin_server(
    webserver: WebserverController, mass_minimal: MusicAssistant
) -> None:
    """Without a Sendspin server there is no URL, and no wait for a sign-in either."""
    assert mass_minimal.get_provider("sendspin") is None

    async with asyncio.timeout(1):
        assert await webserver.internal_sendspin_url_for_webrtc_session("session-a") is None


def _unsigned_session(
    webserver: WebserverController, monkeypatch: pytest.MonkeyPatch, valid_tokens: set[str]
) -> WebsocketClientHandler:
    """
    Build an API connection that has not signed in, on a server that accepts the given tokens.

    :param webserver: WebserverController the connection belongs to.
    :param monkeypatch: Used to stand in for the token lookup and the answer to the client.
    :param valid_tokens: The access tokens the server accepts, all of the shared guest account.
    """

    async def authenticate_with_token(token: str) -> User | None:
        return _GUEST_USER if token in valid_tokens else None

    monkeypatch.setattr(webserver.auth, "authenticate_with_token", authenticate_with_token)
    monkeypatch.setattr(webserver.auth, "get_token_id_from_token", AsyncMock(return_value="id"))
    monkeypatch.setattr(websocket_client, "with_derived_provider_filter", lambda _mass, user: user)
    session = WebsocketClientHandler(
        webserver, make_mocked_request("GET", "/ws", app=web.Application())
    )
    monkeypatch.setattr(session, "_send_message", AsyncMock())
    return session


async def _sign_in(session: WebsocketClientHandler, token: str) -> None:
    """Send the auth command with the given access token on an API connection."""
    await session._handle_auth_command(
        CommandMessage(message_id="1", command="auth", args={"token": token})
    )


def _forwarded_ws(dialed_from: tuple[str | int, ...]) -> ClientWebSocketResponse:
    """
    Build the webserver's connection to the Sendspin server for a forwarded player.

    :param dialed_from: The local socket address of that connection.
    """
    forwarded_ws = MagicMock()
    forwarded_ws.get_extra_info.side_effect = {"sockname": dialed_from}.get
    return cast("ClientWebSocketResponse", forwarded_ws)


def _request_naming_webrtc_session(session_id: str) -> web.Request:
    """
    Build an API websocket request that names a WebRTC session without being the gateway's.

    :param session_id: Id of the WebRTC session the request names.
    """
    transport = MagicMock()
    transport.get_extra_info.side_effect = {"peername": ("127.0.0.1", 59999)}.get
    return make_mocked_request(
        "GET", f"/ws?webrtc_session_id={session_id}", app=web.Application(), transport=transport
    )


def _ingress_request(client_key: str, ha_user_id: str = "ha-user") -> web.Request:
    """
    Build an API websocket request relayed by Home Assistant Ingress for a browser.

    :param client_key: The key the browser identifies itself with.
    :param ha_user_id: Id of the Home Assistant user the browser is signed in as.
    """
    app = web.Application()
    app["ingress_site"] = (_INGRESS_IP, INGRESS_SERVER_PORT)
    extra_info = {
        "sockname": (_INGRESS_IP, INGRESS_SERVER_PORT),
        "peername": (HASSIO_SUPERVISOR_IP, 54321),
    }
    transport = MagicMock()
    transport.get_extra_info.side_effect = extra_info.get
    return make_mocked_request(
        "GET",
        f"/ws?ingress_client_key={client_key}",
        headers={"X-Remote-User-ID": ha_user_id},
        app=app,
        transport=transport,
    )
