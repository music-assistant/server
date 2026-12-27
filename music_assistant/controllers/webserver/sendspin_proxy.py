"""
Sendspin WebSocket proxy handler for Music Assistant.

This module provides an authenticated WebSocket proxy to the internal Sendspin server,
allowing web clients to connect through the main webserver instead of requiring direct
access to the Sendspin port.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import TYPE_CHECKING, Final

import aiohttp
from aiohttp import ClientConnectorError, WSMessage, WSMsgType, web

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    INGRESS_CLIENT_KEY,
    get_authenticated_user,
    is_request_from_ingress_proxy,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from music_assistant_models.auth import User

    from music_assistant.controllers.webserver import WebserverController
    from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler

    # tells whether an API connection belongs to the browser or app behind a proxy connection
    type _OwnApiConnectionCheck = Callable[[WebsocketClientHandler], bool]

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.sendspin_proxy")

# How long a client gets to send its auth message
AUTH_TIMEOUT: Final = 10


class SendspinProxyHandler:
    """Handler for proxying WebSocket connections to the internal Sendspin server."""

    def __init__(self, webserver: WebserverController) -> None:
        """
        Initialize the Sendspin proxy handler.

        :param webserver: The webserver controller instance.
        """
        self.webserver = webserver
        self.mass = webserver.mass
        self.logger = LOGGER

    async def handle_sendspin_proxy(self, request: web.Request) -> web.WebSocketResponse:
        """
        Handle incoming WebSocket connection and proxy to internal Sendspin server.

        Authentication is required as the first message. The client must send:
        {"type": "auth", "token": "<access_token>"}

        Home Assistant Ingress authenticates the request itself, so an Ingress client
        sends no token and only needs the auth message to tell which browser it is:
        {"type": "auth", "ingress_client_key": "<key>"},
        with the same key it passes as ingress_client_key query parameter on its API
        websocket. Either auth message is answered with {"type": "auth_ok"}.

        After successful authentication, all messages are proxied bidirectionally, and the
        player that connects is bound to the API connections of the same browser or app.

        :param request: The incoming HTTP request to upgrade to WebSocket.
        :return: The WebSocket response.
        """
        wsock = web.WebSocketResponse(heartbeat=25)
        await wsock.prepare(request)

        self.logger.debug("Sendspin proxy connection from %s", request.remote)

        pending_msg: WSMessage | None = None
        is_own_api_connection: _OwnApiConnectionCheck | None = None
        token_id: str | None = None
        # Check for ingress authentication (HA handles auth via headers)
        if is_request_from_ingress_proxy(request):
            user = await get_authenticated_user(request)
            if not user:
                self.logger.warning(
                    "Ingress auth failed for sendspin proxy from %s", request.remote
                )
                await wsock.close(code=4001, message=b"Ingress authentication failed")
                return wsock
            self.logger.debug("Sendspin proxy authenticated via ingress: %s", user.username)
            pending_msg, is_own_api_connection = await self._receive_ingress_auth(wsock, request)
            if wsock.closed:
                return wsock
        else:
            # Regular auth via first message
            try:
                authenticated = await self._authenticate(wsock)
                if not authenticated:
                    return wsock
                user, token_id, is_own_api_connection = authenticated
            except TimeoutError:
                self.logger.warning("Auth timeout for sendspin proxy from %s", request.remote)
                await wsock.close(code=4001, message=b"Authentication timeout")
                return wsock
            except Exception:
                self.logger.exception("Auth error for sendspin proxy")
                await wsock.close(code=4001, message=b"Authentication error")
                return wsock

        # The internal Sendspin server may not be ready yet during startup
        # (it starts in the provider load phase, after the webserver).
        # Retry a few times with backoff to handle this race condition.
        try:
            internal_ws = None
            for attempt in range(5):
                if (
                    sendspin_url := self.webserver.internal_sendspin_url_for_user(user)
                ) is not None:
                    try:
                        internal_ws = await self.mass.http_session.ws_connect(sendspin_url)
                        break
                    except ClientConnectorError:
                        if attempt == 4:
                            self.logger.exception("Failed to connect to internal Sendspin server")
                            await wsock.close(code=1011, message=b"Internal server error")
                            return wsock
                if attempt < 4:
                    await asyncio.sleep(0.5 * (attempt + 1))
            if internal_ws is None:
                raise RuntimeError("No Sendspin provider is loaded")  # noqa: TRY301 - handled by except below
        except Exception:
            self.logger.exception("Failed to connect to internal Sendspin server")
            await wsock.close(code=1011, message=b"Internal server error")
            return wsock
        self.logger.debug("Sendspin proxy authenticated and connected for %s", request.remote)

        # Bind the player that connects to this session's websocket client(s)
        # This allows the player controller to auto-whitelist this (web)player
        # without modifying the user's player_filter list
        forwarding = self.webserver.forwarded_sendspin_connection(
            internal_ws, is_own_api_connection, user_id=user.user_id, token_id=token_id
        )
        await self._proxy_connection(wsock, internal_ws, pending_msg, forwarding)
        return wsock

    async def _authenticate(
        self, wsock: web.WebSocketResponse
    ) -> tuple[User, str | None, _OwnApiConnectionCheck] | None:
        """
        Wait for and validate authentication message.

        :param wsock: The client WebSocket connection.
        :return: The authenticated user, the id of its token and the check that tells its
            API connections, or None if authentication failed.
        """
        async with asyncio.timeout(AUTH_TIMEOUT):
            msg = await wsock.receive()

        if msg.type != WSMsgType.TEXT:
            await wsock.close(code=4001, message=b"Expected text message for auth")
            return None

        try:
            auth_data = json.loads(msg.data)
        except json.JSONDecodeError:
            await wsock.close(code=4001, message=b"Invalid JSON in auth message")
            return None

        if auth_data.get("type") != "auth":
            await wsock.close(code=4001, message=b"First message must be auth")
            return None

        token = auth_data.get("token")
        if not token:
            await wsock.close(code=4001, message=b"Token required in auth message")
            return None

        user = await self.webserver.auth.authenticate_with_token(token)
        if not user:
            await wsock.close(code=4001, message=b"Invalid or expired token")
            return None

        token_id = await self.webserver.auth.get_token_id_from_token(token)
        self.logger.debug("Sendspin proxy authenticated user: %s", user.username)
        await wsock.send_str('{"type": "auth_ok"}')
        # Party guests all share one guest account, so the token (one per guest device)
        # decides which sessions (all tabs of that browser) a web player belongs to,
        # not the user.
        return user, token_id, lambda client: client.matches_token(token)

    async def _receive_ingress_auth(
        self, wsock: web.WebSocketResponse, request: web.Request
    ) -> tuple[WSMessage | None, _OwnApiConnectionCheck | None]:
        """
        Wait for the optional auth message of an Ingress client.

        A client that does not tell which browser it is starts with its first Sendspin
        message instead.

        :param wsock: The client WebSocket connection.
        :param request: The incoming HTTP request.
        :return: The first message of the client when it is not an auth message, so it can
            still be forwarded, and the check that tells the API connections of its browser
            when it sent one.
        """
        try:
            msg = await wsock.receive(timeout=AUTH_TIMEOUT)
        except TimeoutError:
            return None, None
        if msg.type == WSMsgType.BINARY:
            return msg, None
        if msg.type != WSMsgType.TEXT:
            return None, None
        try:
            auth_data = json.loads(msg.data)
        except json.JSONDecodeError:
            return msg, None
        if not isinstance(auth_data, dict) or auth_data.get("type") != "auth":
            return msg, None

        client_key = auth_data.get(INGRESS_CLIENT_KEY)
        ha_user_id = request.headers.get("X-Remote-User-ID")
        await wsock.send_str('{"type": "auth_ok"}')
        if not client_key or not ha_user_id:
            return None, None
        # Ingress connections hold no token, so the key a browser identifies itself with,
        # together with the Home Assistant user it is signed in as, decides which
        # connections a web player belongs to.
        return None, lambda client: client.matches_ingress_client(ha_user_id, client_key)

    async def _proxy_connection(
        self,
        client_ws: web.WebSocketResponse,
        internal_ws: aiohttp.ClientWebSocketResponse,
        pending_msg: WSMessage | None,
        forwarding: AbstractContextManager[None],
    ) -> None:
        """
        Proxy a client to the internal Sendspin server and close both connections after.

        :param client_ws: The client WebSocket connection.
        :param internal_ws: The internal Sendspin server WebSocket connection.
        :param pending_msg: A client message received before proxying started, sent first.
        :param forwarding: What to hold while the connection is proxied.
        """
        try:
            with forwarding:
                await self._proxy_messages(client_ws, internal_ws, pending_msg)
        finally:
            if not internal_ws.closed:
                await internal_ws.close()
            if not client_ws.closed:
                await client_ws.close()

    async def _proxy_messages(
        self,
        client_ws: web.WebSocketResponse,
        internal_ws: aiohttp.ClientWebSocketResponse,
        pending_msg: WSMessage | None = None,
    ) -> None:
        """
        Proxy messages bidirectionally between client and internal Sendspin server.

        :param client_ws: The client WebSocket connection.
        :param internal_ws: The internal Sendspin server WebSocket connection.
        :param pending_msg: A client message received before proxying started, sent first.
        """
        client_to_internal = asyncio.create_task(
            self._forward_client_to_internal(client_ws, internal_ws, pending_msg)
        )
        internal_to_client = asyncio.create_task(
            self._forward_internal_to_client(client_ws, internal_ws)
        )

        done, pending = await asyncio.wait(
            [client_to_internal, internal_to_client],
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in pending:
            task.cancel()
        peer_results = await asyncio.gather(*pending, return_exceptions=True)

        # collect everything first so cleanup failures cannot mask the primary error
        unexpected: list[BaseException] = []
        for task in done:
            with contextlib.suppress(asyncio.CancelledError):
                if exc := task.exception():
                    self._collect_proxy_exception(exc, unexpected)
        for result in peer_results:
            if isinstance(result, BaseException):
                self._collect_proxy_exception(result, unexpected)
        if not unexpected:
            return
        for extra in unexpected[1:]:
            self.logger.warning(
                "Additional Sendspin proxy error while forwarding: %s",
                extra,
            )
        raise unexpected[0]

    def _collect_proxy_exception(
        self,
        exc: BaseException,
        unexpected: list[BaseException],
    ) -> None:
        """Log expected transport disconnects; collect anything else."""
        if isinstance(exc, asyncio.CancelledError):
            return
        if isinstance(
            exc,
            (ConnectionError, aiohttp.ClientError, asyncio.IncompleteReadError, EOFError),
        ):
            self.logger.debug("Sendspin proxy connection closed while forwarding: %s", exc)
            return
        unexpected.append(exc)

    async def _forward_client_to_internal(
        self,
        client_ws: web.WebSocketResponse,
        internal_ws: aiohttp.ClientWebSocketResponse,
        pending_msg: WSMessage | None,
    ) -> None:
        """
        Forward messages from client to internal Sendspin server.

        :param client_ws: The client WebSocket connection.
        :param internal_ws: The internal Sendspin server WebSocket connection.
        :param pending_msg: A client message received before proxying started, sent first.
        """
        if pending_msg is not None:
            await self._forward_message(pending_msg, internal_ws)
        async for msg in client_ws:
            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                await self._forward_message(msg, internal_ws)
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                if msg.type == WSMsgType.ERROR:
                    self.logger.debug("Sendspin proxy client transport error: %s", msg.data)
                break

    async def _forward_internal_to_client(
        self,
        client_ws: web.WebSocketResponse,
        internal_ws: aiohttp.ClientWebSocketResponse,
    ) -> None:
        """
        Forward messages from internal Sendspin server to client.

        :param client_ws: The client WebSocket connection.
        :param internal_ws: The internal Sendspin server WebSocket connection.
        """
        async for msg in internal_ws:
            if msg.type == WSMsgType.TEXT:
                await client_ws.send_str(msg.data)
            elif msg.type == WSMsgType.BINARY:
                await client_ws.send_bytes(msg.data)
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                if msg.type == WSMsgType.ERROR:
                    self.logger.debug("Sendspin proxy internal transport error: %s", msg.data)
                break

    async def _forward_message(
        self, msg: WSMessage, internal_ws: aiohttp.ClientWebSocketResponse
    ) -> None:
        """
        Forward a text or binary client message to the internal Sendspin server.

        :param msg: The client message.
        :param internal_ws: The internal Sendspin server WebSocket connection.
        """
        if msg.type == WSMsgType.TEXT:
            await internal_ws.send_str(msg.data)
        else:
            await internal_ws.send_bytes(msg.data)
