"""Tests for the Sendspin WebSocket proxy handler."""

import asyncio
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import ClientConnectorError, web
from aiohttp.test_utils import TestServer, make_mocked_request
from music_assistant_models.auth import User, UserRole

from music_assistant.controllers.webserver import sendspin_proxy
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.sendspin_proxy import SendspinProxyHandler
from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler

_USER = User(user_id="user", username="user", role=UserRole.USER)
_OTHER_USER = User(user_id="other", username="other", role=UserRole.USER)
# the user each access token signs in
_TOKEN_USERS = {"token-a": _USER, "token-b": _USER, "token-c": _OTHER_USER}
# the Home Assistant user header the Ingress proxy sets on every request it relays
_INGRESS_HEADERS = {"X-Remote-User-ID": "ha-user"}
_HELLO = '{"type": "client/hello", "payload": {"client_id": "web-1"}}'
# sent by the fake internal Sendspin server as soon as the proxy connects to it
_INTERNAL_GREETING = '{"type": "internal/connected"}'
# an audio frame the fake internal Sendspin server sends right after its greeting
_INTERNAL_AUDIO = b"\x01\x02"


@dataclass
class _ProxyServer:
    """A Sendspin proxy in front of a fake internal Sendspin server, both on real sockets."""

    url: str
    # where the fake internal Sendspin server itself listens
    internal_url: str
    webserver: MagicMock
    session: aiohttp.ClientSession
    # messages the internal Sendspin server received through the proxy
    received: asyncio.Queue[aiohttp.WSMessage]


@pytest.fixture
async def proxy_server() -> AsyncGenerator[_ProxyServer]:
    """
    Run the Sendspin proxy against a fake internal Sendspin server.

    The webserver is a stand-in that binds players the way the webserver controller does,
    and the fake server reports each client that says hello to it, as the Sendspin
    provider does for a client that connected.
    """
    received: asyncio.Queue[aiohttp.WSMessage] = asyncio.Queue()
    webserver = MagicMock()
    webserver.clients = set()
    webserver._forwarded_sendspin_connections = {}
    webserver.forwarded_sendspin_connection = partial(
        WebserverController.forwarded_sendspin_connection, webserver
    )
    webserver.bind_forwarded_sendspin_player = partial(
        WebserverController.bind_forwarded_sendspin_player, webserver
    )
    webserver.disconnect_websockets_for_user = partial(
        WebserverController.disconnect_websockets_for_user, webserver
    )
    webserver.disconnect_websockets_for_token = partial(
        WebserverController.disconnect_websockets_for_token, webserver
    )
    webserver._close_forwarded_sendspin_connections = partial(
        WebserverController._close_forwarded_sendspin_connections, webserver
    )
    webserver.mass.create_task = asyncio.create_task

    async def internal_sendspin(request: web.Request) -> web.WebSocketResponse:
        wsock = web.WebSocketResponse()
        await wsock.prepare(request)
        await wsock.send_str(_INTERNAL_GREETING)
        await wsock.send_bytes(_INTERNAL_AUDIO)
        async for msg in wsock:
            if client_id := _hello_client_id(msg):
                webserver.bind_forwarded_sendspin_player(
                    wsock.get_extra_info("peername"), client_id
                )
            received.put_nowait(msg)
        return wsock

    internal_app = web.Application()
    internal_app.router.add_get("/sendspin", internal_sendspin)
    async with TestServer(internal_app) as internal, aiohttp.ClientSession() as session:
        internal_url = str(internal.make_url("/sendspin"))
        webserver.internal_sendspin_url_for_user.return_value = internal_url
        webserver.mass.http_session = session
        webserver.auth.authenticate_with_token = AsyncMock(
            side_effect=lambda token: _TOKEN_USERS.get(token)
        )
        webserver.auth.get_token_id_from_token = AsyncMock(
            side_effect=lambda token: f"id-of-{token}"
        )
        proxy_app = web.Application()
        proxy_app.router.add_get("/sendspin", SendspinProxyHandler(webserver).handle_sendspin_proxy)
        async with TestServer(proxy_app) as proxy:
            yield _ProxyServer(
                str(proxy.make_url("/sendspin")), internal_url, webserver, session, received
            )


@pytest.fixture
def ingress(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat every proxy request as relayed by Home Assistant Ingress for a signed-in user."""
    monkeypatch.setattr(sendspin_proxy, "is_request_from_ingress_proxy", lambda _request: True)
    monkeypatch.setattr(sendspin_proxy, "get_authenticated_user", AsyncMock(return_value=_USER))


@pytest.fixture
def mock_webserver() -> MagicMock:
    """Create a mock webserver controller."""
    webserver = MagicMock()
    webserver.mass = MagicMock()
    webserver.mass.http_session = MagicMock()
    return webserver


@pytest.fixture
def handler(mock_webserver: MagicMock) -> SendspinProxyHandler:
    """Create a SendspinProxyHandler with mocked dependencies."""
    return SendspinProxyHandler(mock_webserver)


def _hello_client_id(msg: aiohttp.WSMessage) -> str | None:
    """Return the client id of a Sendspin hello message, or None for any other message."""
    if msg.type != aiohttp.WSMsgType.TEXT:
        return None
    try:
        message = json.loads(msg.data)
    except json.JSONDecodeError:
        return None
    if not isinstance(message, dict) or message.get("type") != "client/hello":
        return None
    client_id: str = message["payload"]["client_id"]
    return client_id


def _api_connection(
    webserver: MagicMock,
    *,
    token: str | None = None,
    ha_user_id: str | None = None,
    ingress_client_key: str | None = None,
) -> WebsocketClientHandler:
    """
    Add an API connection to the webserver.

    :param webserver: The webserver the connection belongs to.
    :param token: The access token the connection signed in with.
    :param ha_user_id: Id of the Home Assistant user an Ingress connection came in for.
    :param ingress_client_key: The key the browser of an Ingress connection identifies with.
    """
    client = WebsocketClientHandler(webserver, make_mocked_request("GET", "/ws"))
    client._current_token = token
    client._ingress_user_id = ha_user_id
    client._ingress_client_key = ingress_client_key
    webserver.clients.add(client)
    return client


def _assert_forwarded_without_api_connection(webserver: MagicMock) -> None:
    """Assert that one connection is forwarded, and that it belongs to no API connection."""
    [forwarded] = webserver._forwarded_sendspin_connections.values()
    assert forwarded.is_own_api_connection is None


async def _sign_in(client: aiohttp.ClientWebSocketResponse, token: str) -> None:
    """Sign a proxied client in and wait until it is forwarded."""
    await client.send_json({"type": "auth", "token": token})
    assert await client.receive_json(timeout=5) == {"type": "auth_ok"}
    await _receive_greeting(client)


async def _receive_greeting(client: aiohttp.ClientWebSocketResponse) -> None:
    """Receive what the fake internal Sendspin server sends every client that connects."""
    assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
    assert await client.receive_bytes(timeout=5) == _INTERNAL_AUDIO


async def _assert_closed(client: aiohttp.ClientWebSocketResponse) -> None:
    """Assert that the next thing a client receives is the server closing its connection."""
    closing = await client.receive(timeout=5)
    assert closing.type == aiohttp.WSMsgType.CLOSE


async def _assert_still_forwarded(
    proxy_server: _ProxyServer, client: aiohttp.ClientWebSocketResponse
) -> None:
    """Assert that a frame of the client still reaches the internal Sendspin server."""
    await client.send_str("still here")
    forwarded = await asyncio.wait_for(proxy_server.received.get(), 5)
    assert forwarded.data == "still here"


def _make_connector_error() -> ClientConnectorError:
    """Create a realistic ClientConnectorError for testing."""
    connection_key = MagicMock()
    return ClientConnectorError(connection_key, OSError(111, "Connection refused"))


async def test_proxy_dials_the_webserver_url(
    handler: SendspinProxyHandler, mock_webserver: MagicMock
) -> None:
    """Verify the proxy connects to the URL resolved by the webserver controller."""
    internal_url = "ws://127.0.0.1:8927/sendspin"
    mock_ws_response = AsyncMock(spec=web.WebSocketResponse)
    mock_ws_response.closed = False
    mock_webserver.internal_sendspin_url_for_user.return_value = internal_url

    mock_internal_ws = AsyncMock()
    mock_internal_ws.closed = False
    mock_ws_connect = AsyncMock(return_value=mock_internal_ws)
    authenticated_user = MagicMock()

    with (
        patch.object(
            handler, "_authenticate", return_value=(authenticated_user, "token-id", MagicMock())
        ),
        patch.object(handler, "_proxy_messages", new_callable=AsyncMock),
        patch("aiohttp.web.WebSocketResponse", return_value=mock_ws_response),
        patch.object(handler.mass, "http_session", create=True) as mock_session,
        patch(
            "music_assistant.controllers.webserver.sendspin_proxy.is_request_from_ingress_proxy",
            return_value=False,
        ),
    ):
        mock_session.ws_connect = mock_ws_connect
        request = make_mocked_request("GET", "/sendspin")
        await handler.handle_sendspin_proxy(request)

    mock_ws_connect.assert_awaited_once_with(internal_url)
    # the authenticated user decides which roles the forwarded connection may activate
    mock_webserver.internal_sendspin_url_for_user.assert_called_once_with(authenticated_user)


class TestSendspinProxyRetry:
    """Tests for the retry logic when connecting to the internal Sendspin server."""

    async def test_retries_on_connection_refused(self, handler: SendspinProxyHandler) -> None:
        """Verify the proxy retries on ClientConnectorError before giving up."""
        mock_ws_response = AsyncMock(spec=web.WebSocketResponse)
        mock_ws_response.closed = False

        connector_error = _make_connector_error()

        mock_internal_ws = AsyncMock()
        mock_internal_ws.closed = False
        mock_ws_connect = AsyncMock(
            side_effect=[connector_error, connector_error, mock_internal_ws]
        )

        with (
            patch.object(
                handler, "_authenticate", return_value=(MagicMock(), "token-id", MagicMock())
            ),
            patch.object(handler, "_proxy_messages", new_callable=AsyncMock),
            patch("aiohttp.web.WebSocketResponse", return_value=mock_ws_response),
            patch.object(handler.mass, "http_session", create=True) as mock_session,
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.is_request_from_ingress_proxy",
                return_value=False,
            ),
        ):
            mock_session.ws_connect = mock_ws_connect
            request = make_mocked_request("GET", "/sendspin")
            await handler.handle_sendspin_proxy(request)

        assert mock_ws_connect.call_count == 3
        assert mock_sleep.call_count == 2
        # Verify backoff: 0.5s, then 1.0s
        mock_sleep.assert_any_call(0.5)
        mock_sleep.assert_any_call(1.0)

    async def test_waits_for_the_sendspin_provider_to_load(
        self, handler: SendspinProxyHandler, mock_webserver: MagicMock
    ) -> None:
        """Verify the proxy retries until the Sendspin provider has loaded."""
        internal_url = "ws://127.0.0.1:8927/sendspin"
        mock_ws_response = AsyncMock(spec=web.WebSocketResponse)
        mock_ws_response.closed = False
        mock_webserver.internal_sendspin_url_for_user.side_effect = [None, internal_url]
        mock_internal_ws = AsyncMock()
        mock_internal_ws.closed = False
        mock_ws_connect = AsyncMock(return_value=mock_internal_ws)

        with (
            patch.object(
                handler, "_authenticate", return_value=(MagicMock(), "token-id", MagicMock())
            ),
            patch.object(handler, "_proxy_messages", new_callable=AsyncMock),
            patch("aiohttp.web.WebSocketResponse", return_value=mock_ws_response),
            patch.object(handler.mass, "http_session", create=True) as mock_session,
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.asyncio.sleep",
                new_callable=AsyncMock,
            ),
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.is_request_from_ingress_proxy",
                return_value=False,
            ),
        ):
            mock_session.ws_connect = mock_ws_connect
            request = make_mocked_request("GET", "/sendspin")
            await handler.handle_sendspin_proxy(request)

        mock_ws_connect.assert_awaited_once_with(internal_url)

    async def test_gives_up_after_max_retries(self, handler: SendspinProxyHandler) -> None:
        """Verify the proxy closes the client websocket after exhausting retries."""
        mock_ws_response = AsyncMock(spec=web.WebSocketResponse)
        mock_ws_response.closed = False

        connector_error = _make_connector_error()
        mock_ws_connect = AsyncMock(side_effect=connector_error)

        with (
            patch.object(
                handler, "_authenticate", return_value=(MagicMock(), "token-id", MagicMock())
            ),
            patch("aiohttp.web.WebSocketResponse", return_value=mock_ws_response),
            patch.object(handler.mass, "http_session", create=True) as mock_session,
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.asyncio.sleep",
                new_callable=AsyncMock,
            ),
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.is_request_from_ingress_proxy",
                return_value=False,
            ),
        ):
            mock_session.ws_connect = mock_ws_connect
            request = make_mocked_request("GET", "/sendspin")
            result = await handler.handle_sendspin_proxy(request)

        assert mock_ws_connect.call_count == 5
        mock_ws_response.close.assert_called_once_with(code=1011, message=b"Internal server error")
        assert result is mock_ws_response

    async def test_does_not_retry_on_other_exceptions(self, handler: SendspinProxyHandler) -> None:
        """Verify non-connection errors are not retried and websocket is closed cleanly."""
        mock_ws_response = AsyncMock(spec=web.WebSocketResponse)
        mock_ws_response.closed = False

        mock_ws_connect = AsyncMock(side_effect=TypeError("unexpected error"))

        with (
            patch.object(
                handler, "_authenticate", return_value=(MagicMock(), "token-id", MagicMock())
            ),
            patch("aiohttp.web.WebSocketResponse", return_value=mock_ws_response),
            patch.object(handler.mass, "http_session", create=True) as mock_session,
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.is_request_from_ingress_proxy",
                return_value=False,
            ),
        ):
            mock_session.ws_connect = mock_ws_connect
            request = make_mocked_request("GET", "/sendspin")
            result = await handler.handle_sendspin_proxy(request)

        assert mock_ws_connect.call_count == 1
        mock_ws_response.close.assert_called_once_with(code=1011, message=b"Internal server error")
        assert result is mock_ws_response


class TestSendspinProxyMessages:
    """Tests for bidirectional proxy task handling."""

    async def test_expected_disconnect_is_consumed(self, handler: SendspinProxyHandler) -> None:
        """Verify normal client disconnects do not leak as unretrieved task exceptions."""

        async def raise_disconnect(*_: object) -> None:
            raise ConnectionError("Connection lost")

        async def wait_forever(*_: object) -> None:
            await asyncio.Event().wait()

        with (
            patch.object(handler, "_forward_internal_to_client", new=raise_disconnect),
            patch.object(handler, "_forward_client_to_internal", new=wait_forever),
        ):
            await handler._proxy_messages(MagicMock(), MagicMock())

    async def test_unexpected_forwarding_error_is_raised(
        self, handler: SendspinProxyHandler
    ) -> None:
        """Verify unexpected proxy task errors are still surfaced."""

        async def raise_unexpected(*_: object) -> None:
            raise RuntimeError("boom")

        async def wait_forever(*_: object) -> None:
            await asyncio.Event().wait()

        with (
            patch.object(handler, "_forward_internal_to_client", new=raise_unexpected),
            patch.object(handler, "_forward_client_to_internal", new=wait_forever),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await handler._proxy_messages(MagicMock(), MagicMock())

    async def test_primary_error_is_not_masked_by_peer_cleanup_failure(
        self, handler: SendspinProxyHandler
    ) -> None:
        """The first real failure must survive even if the peer task also errors."""

        async def raise_primary(*_: object) -> None:
            raise RuntimeError("primary failure")

        async def raise_on_cancel(*_: object) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise RuntimeError("secondary cleanup failure") from None

        with (
            patch.object(handler, "_forward_internal_to_client", new=raise_primary),
            patch.object(handler, "_forward_client_to_internal", new=raise_on_cancel),
            pytest.raises(RuntimeError, match="primary failure"),
        ):
            await handler._proxy_messages(MagicMock(), MagicMock())

    @pytest.mark.parametrize(
        "exc",
        [
            aiohttp.ClientError("handshake failed"),
            asyncio.IncompleteReadError(b"", 1),
        ],
    )
    async def test_expected_transport_errors_are_consumed(
        self, handler: SendspinProxyHandler, exc: BaseException
    ) -> None:
        """Normal aiohttp/stream disconnects must not bubble up as 500s."""

        async def raise_disconnect(*_: object) -> None:
            raise exc

        async def wait_forever(*_: object) -> None:
            await asyncio.Event().wait()

        with (
            patch.object(handler, "_forward_internal_to_client", new=raise_disconnect),
            patch.object(handler, "_forward_client_to_internal", new=wait_forever),
        ):
            await handler._proxy_messages(MagicMock(), MagicMock())


class TestSendspinProxyAuth:
    """Tests for the auth message and the API connections its player is bound to."""

    async def test_token_auth_binds_the_player_that_connects(
        self, proxy_server: _ProxyServer
    ) -> None:
        """The player a direct client connects is bound to the API connections with its token."""
        own_tab = _api_connection(proxy_server.webserver, token="token-a")
        other_tab = _api_connection(proxy_server.webserver, token="token-a")
        other_device = _api_connection(proxy_server.webserver, token="token-b")
        signed_out = _api_connection(proxy_server.webserver)

        async with proxy_server.session.ws_connect(proxy_server.url) as client:
            await client.send_json({"type": "auth", "token": "token-a"})
            assert await client.receive_json(timeout=5) == {"type": "auth_ok"}
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            await client.send_str(_HELLO)
            forwarded = await asyncio.wait_for(proxy_server.received.get(), 5)

        assert forwarded.data == _HELLO
        assert own_tab._sendspin_player_id == "web-1"
        assert other_tab._sendspin_player_id == "web-1"
        assert other_device._sendspin_player_id is None
        assert signed_out._sendspin_player_id is None

    async def test_client_id_in_the_auth_message_plays_no_role(
        self, proxy_server: _ProxyServer
    ) -> None:
        """The player that connects to the Sendspin server is bound, whatever the auth message says."""
        own_tab = _api_connection(proxy_server.webserver, token="token-a")

        async with proxy_server.session.ws_connect(proxy_server.url) as client:
            await client.send_json({"type": "auth", "token": "token-a", "client_id": "web-9"})
            assert await client.receive_json(timeout=5) == {"type": "auth_ok"}
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            assert own_tab._sendspin_player_id is None
            await client.send_str(_HELLO)
            await asyncio.wait_for(proxy_server.received.get(), 5)

        assert own_tab._sendspin_player_id == "web-1"

    async def test_client_that_did_not_come_through_the_proxy_binds_nothing(
        self, proxy_server: _ProxyServer
    ) -> None:
        """A client that dialed the Sendspin server itself is bound to no API connection."""
        own_tab = _api_connection(proxy_server.webserver, token="token-a")

        async with proxy_server.session.ws_connect(proxy_server.url) as proxied:
            await proxied.send_json({"type": "auth", "token": "token-a"})
            assert await proxied.receive_json(timeout=5) == {"type": "auth_ok"}
            assert await proxied.receive_str(timeout=5) == _INTERNAL_GREETING

            async with proxy_server.session.ws_connect(proxy_server.internal_url) as direct:
                await direct.send_str('{"type": "client/hello", "payload": {"client_id": "web-2"}}')
                await asyncio.wait_for(proxy_server.received.get(), 5)
            assert own_tab._sendspin_player_id is None

            await proxied.send_str(_HELLO)
            await asyncio.wait_for(proxy_server.received.get(), 5)

        assert own_tab._sendspin_player_id == "web-1"

    async def test_forwarded_connection_is_forgotten_once_it_closed(
        self, proxy_server: _ProxyServer
    ) -> None:
        """The webserver holds a forwarded connection only for as long as it is proxied."""
        webserver = proxy_server.webserver
        _api_connection(webserver, token="token-a")

        async with proxy_server.session.ws_connect(proxy_server.url) as client:
            await client.send_json({"type": "auth", "token": "token-a"})
            assert await client.receive_json(timeout=5) == {"type": "auth_ok"}
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            assert len(webserver._forwarded_sendspin_connections) == 1

        # the proxy lets go of it once it noticed that the client left
        for _ in range(500):
            if not webserver._forwarded_sendspin_connections:
                break
            await asyncio.sleep(0.01)
        assert not webserver._forwarded_sendspin_connections

    @pytest.mark.usefixtures("ingress")
    async def test_ingress_auth_binds_the_player_to_the_browser(
        self, proxy_server: _ProxyServer
    ) -> None:
        """An Ingress auth message tells the browser without a token, and is not forwarded."""
        webserver = proxy_server.webserver
        own_tab = _api_connection(webserver, ha_user_id="ha-user", ingress_client_key="key-a")
        other_browser = _api_connection(webserver, ha_user_id="ha-user", ingress_client_key="key-b")
        other_user = _api_connection(webserver, ha_user_id="other-user", ingress_client_key="key-a")

        async with proxy_server.session.ws_connect(
            proxy_server.url, headers=_INGRESS_HEADERS
        ) as client:
            await client.send_json({"type": "auth", "ingress_client_key": "key-a"})
            assert await client.receive_json(timeout=5) == {"type": "auth_ok"}
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            await client.send_str(_HELLO)
            forwarded = await asyncio.wait_for(proxy_server.received.get(), 5)

        assert forwarded.data == _HELLO
        assert own_tab._sendspin_player_id == "web-1"
        assert other_browser._sendspin_player_id is None
        assert other_user._sendspin_player_id is None

    @pytest.mark.usefixtures("ingress")
    @pytest.mark.parametrize(
        ("headers", "auth_message"),
        [
            (_INGRESS_HEADERS, {"type": "auth"}),
            ({}, {"type": "auth", "ingress_client_key": "key-a"}),
        ],
        ids=["no_client_key", "no_user_id"],
    )
    async def test_ingress_auth_that_does_not_tell_the_browser_binds_nothing(
        self, proxy_server: _ProxyServer, headers: dict[str, str], auth_message: dict[str, str]
    ) -> None:
        """Without the key of its browser and its user a player is bound to no API connection."""
        webserver = proxy_server.webserver
        # connections that hold just as little as the client told about itself
        api_connections = [
            _api_connection(webserver),
            _api_connection(webserver, ha_user_id="ha-user"),
            _api_connection(webserver, ingress_client_key="key-a"),
        ]

        async with proxy_server.session.ws_connect(proxy_server.url, headers=headers) as client:
            await client.send_json(auth_message)
            assert await client.receive_json(timeout=5) == {"type": "auth_ok"}
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            await client.send_str(_HELLO)
            await asyncio.wait_for(proxy_server.received.get(), 5)
            _assert_forwarded_without_api_connection(webserver)

        assert [client._sendspin_player_id for client in api_connections] == [None, None, None]

    @pytest.mark.usefixtures("ingress")
    async def test_silent_ingress_client_is_still_proxied(
        self, proxy_server: _ProxyServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An Ingress client that never sends an auth message is proxied once the wait is over."""
        monkeypatch.setattr(sendspin_proxy, "AUTH_TIMEOUT", 0.01)
        async with proxy_server.session.ws_connect(
            proxy_server.url, headers=_INGRESS_HEADERS
        ) as client:
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            await client.send_str(_HELLO)
            forwarded = await asyncio.wait_for(proxy_server.received.get(), 5)
            _assert_forwarded_without_api_connection(proxy_server.webserver)

        assert forwarded.data == _HELLO

    @pytest.mark.usefixtures("ingress")
    @pytest.mark.parametrize("first_msg", [_HELLO, "not json", b"\x00\x01"])
    async def test_first_ingress_message_that_is_not_auth_is_forwarded(
        self, proxy_server: _ProxyServer, first_msg: str | bytes
    ) -> None:
        """A client that starts with a Sendspin message right away does not lose it."""
        async with proxy_server.session.ws_connect(
            proxy_server.url, headers=_INGRESS_HEADERS
        ) as client:
            if isinstance(first_msg, bytes):
                await client.send_bytes(first_msg)
            else:
                await client.send_str(first_msg)
            forwarded = await asyncio.wait_for(proxy_server.received.get(), 5)
            # no auth_ok: the first message the client gets comes from the Sendspin server
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            _assert_forwarded_without_api_connection(proxy_server.webserver)

        assert forwarded.data == first_msg


class TestSendspinProxyRefusals:
    """A client that does not authenticate properly is turned away before it is proxied."""

    @pytest.mark.parametrize(
        ("first_msg", "reason"),
        [
            (b"\x00\x01", "Expected text message for auth"),
            ("not json", "Invalid JSON in auth message"),
            (_HELLO, "First message must be auth"),
            ('{"type": "auth"}', "Token required in auth message"),
        ],
        ids=["binary", "not_json", "not_auth", "no_token"],
    )
    async def test_bad_auth_message_is_refused(
        self, proxy_server: _ProxyServer, first_msg: str | bytes, reason: str
    ) -> None:
        """A first message that is not a token auth message closes the connection."""
        async with proxy_server.session.ws_connect(proxy_server.url) as client:
            if isinstance(first_msg, bytes):
                await client.send_bytes(first_msg)
            else:
                await client.send_str(first_msg)
            closing = await client.receive(timeout=5)

        assert (closing.type, closing.data, closing.extra) == (
            aiohttp.WSMsgType.CLOSE,
            4001,
            reason,
        )
        proxy_server.webserver.auth.authenticate_with_token.assert_not_awaited()

    @pytest.mark.parametrize(
        ("token_check", "reason"),
        [
            ({"return_value": None}, "Invalid or expired token"),
            ({"side_effect": RuntimeError("db gone")}, "Authentication error"),
        ],
        ids=["unknown_token", "failing_check"],
    )
    async def test_token_that_does_not_check_out_is_refused(
        self, proxy_server: _ProxyServer, token_check: dict[str, object], reason: str
    ) -> None:
        """An unknown token or a failing token check closes the connection before it is proxied."""
        proxy_server.webserver.auth.authenticate_with_token.configure_mock(**token_check)
        async with proxy_server.session.ws_connect(proxy_server.url) as client:
            await client.send_json({"type": "auth", "token": "expired", "client_id": "web-1"})
            closing = await client.receive(timeout=5)

        assert (closing.type, closing.data, closing.extra) == (
            aiohttp.WSMsgType.CLOSE,
            4001,
            reason,
        )
        proxy_server.webserver.internal_sendspin_url_for_user.assert_not_called()

    async def test_silent_client_is_refused_after_the_wait(
        self, proxy_server: _ProxyServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A direct client that never authenticates is closed once the wait is over."""
        monkeypatch.setattr(sendspin_proxy, "AUTH_TIMEOUT", 0.01)
        async with proxy_server.session.ws_connect(proxy_server.url) as client:
            closing = await client.receive(timeout=5)

        assert (closing.type, closing.data, closing.extra) == (
            aiohttp.WSMsgType.CLOSE,
            4001,
            "Authentication timeout",
        )

    async def test_ingress_request_without_a_user_is_refused(
        self, proxy_server: _ProxyServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An Ingress request Home Assistant did not sign a user in for is closed right away."""
        monkeypatch.setattr(sendspin_proxy, "is_request_from_ingress_proxy", lambda _request: True)
        monkeypatch.setattr(sendspin_proxy, "get_authenticated_user", AsyncMock(return_value=None))
        async with proxy_server.session.ws_connect(
            proxy_server.url, headers=_INGRESS_HEADERS
        ) as client:
            closing = await client.receive(timeout=5)

        assert (closing.type, closing.data, closing.extra) == (
            aiohttp.WSMsgType.CLOSE,
            4001,
            "Ingress authentication failed",
        )

    async def test_without_a_sendspin_server_the_client_is_closed(
        self, handler: SendspinProxyHandler, mock_webserver: MagicMock
    ) -> None:
        """When no Sendspin server comes up during the retries the client is closed."""
        mock_ws_response = AsyncMock(spec=web.WebSocketResponse)
        mock_ws_response.closed = False
        mock_webserver.internal_sendspin_url_for_user.return_value = None
        mock_ws_connect = AsyncMock()

        with (
            patch.object(
                handler, "_authenticate", return_value=(MagicMock(), "token-id", MagicMock())
            ),
            patch("aiohttp.web.WebSocketResponse", return_value=mock_ws_response),
            patch.object(handler.mass, "http_session", create=True) as mock_session,
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
            patch(
                "music_assistant.controllers.webserver.sendspin_proxy.is_request_from_ingress_proxy",
                return_value=False,
            ),
        ):
            mock_session.ws_connect = mock_ws_connect
            request = make_mocked_request("GET", "/sendspin")
            await handler.handle_sendspin_proxy(request)

        # it waited between all five attempts before giving up
        assert mock_sleep.await_count == 4
        mock_ws_connect.assert_not_awaited()
        mock_ws_response.close.assert_called_once_with(code=1011, message=b"Internal server error")


class TestSendspinProxyForwarding:
    """Frames pass between the client and the Sendspin server in both directions."""

    async def test_audio_passes_both_ways(self, proxy_server: _ProxyServer) -> None:
        """Audio from the Sendspin server reaches the client, and audio from the client the server."""
        async with proxy_server.session.ws_connect(proxy_server.url) as client:
            await client.send_json({"type": "auth", "token": "token-a"})
            assert await client.receive_json(timeout=5) == {"type": "auth_ok"}
            assert await client.receive_str(timeout=5) == _INTERNAL_GREETING
            assert await client.receive_bytes(timeout=5) == _INTERNAL_AUDIO
            await client.send_bytes(b"\x03\x04")
            forwarded = await asyncio.wait_for(proxy_server.received.get(), 5)

        assert forwarded.data == b"\x03\x04"


class TestSendspinProxyDisconnect:
    """A forwarded connection is closed together with the API connections of its user or token."""

    async def test_connections_of_the_user_are_closed(self, proxy_server: _ProxyServer) -> None:
        """Every connection of the user is closed, another user's is still forwarded."""
        async with (
            proxy_server.session.ws_connect(proxy_server.url) as phone,
            proxy_server.session.ws_connect(proxy_server.url) as laptop,
            proxy_server.session.ws_connect(proxy_server.url) as other_user,
        ):
            await _sign_in(phone, "token-a")
            await _sign_in(laptop, "token-b")
            await _sign_in(other_user, "token-c")

            proxy_server.webserver.disconnect_websockets_for_user(_USER.user_id)

            await _assert_closed(phone)
            await _assert_closed(laptop)
            await _assert_still_forwarded(proxy_server, other_user)

    async def test_connection_of_the_token_is_closed(self, proxy_server: _ProxyServer) -> None:
        """The connection of the token is closed, one on another token is still forwarded."""
        async with (
            proxy_server.session.ws_connect(proxy_server.url) as phone,
            proxy_server.session.ws_connect(proxy_server.url) as laptop,
        ):
            await _sign_in(phone, "token-a")
            await _sign_in(laptop, "token-b")

            proxy_server.webserver.disconnect_websockets_for_token("id-of-token-a")

            await _assert_closed(phone)
            await _assert_still_forwarded(proxy_server, laptop)

    @pytest.mark.usefixtures("ingress")
    async def test_silent_ingress_connection_of_the_user_is_closed(
        self, proxy_server: _ProxyServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An Ingress client that did not tell which browser it is, is closed for its user."""
        monkeypatch.setattr(sendspin_proxy, "AUTH_TIMEOUT", 0.01)
        async with proxy_server.session.ws_connect(
            proxy_server.url, headers=_INGRESS_HEADERS
        ) as client:
            await _receive_greeting(client)

            proxy_server.webserver.disconnect_websockets_for_user(_USER.user_id)

            await _assert_closed(client)
