"""The handshake of the websocket routes that carry audio, or what a visualizer draws of it."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from aiohttp import WSMsgType

from music_assistant.constants import HOMEASSISTANT_SYSTEM_USER
from music_assistant.helpers.json import JSON_DECODE_EXCEPTIONS, json_loads

from .auth_middleware import (
    get_authenticated_user,
    has_scope,
    is_request_from_ingress,
    is_request_from_ingress_proxy,
)

if TYPE_CHECKING:
    from aiohttp import web
    from music_assistant_models.auth import Scope, User

    from music_assistant.mass import MusicAssistant

# Maximum time to wait for the handshake messages that precede the audio.
HANDSHAKE_TIMEOUT = 10
# A close frame carries 125 bytes, two of which are taken by the status code.
MAX_CLOSE_REASON_BYTES = 123
REJECTED_CLOSE_CODE = 4001


class WebsocketHandshake:
    """Logs the client of a websocket route in and reads its first messages."""

    def __init__(
        self,
        mass: MusicAssistant,
        logger: logging.Logger,
        client: str,
        log_level: int = logging.WARNING,
    ) -> None:
        """
        Initialize the handshake of a route.

        :param mass: The Music Assistant instance.
        :param logger: Logger of the route.
        :param client: What the log calls a client that is rejected.
        :param log_level: The level a rejection is logged at.
        """
        self.mass = mass
        self.logger = logger
        self._client = client
        self._log_level = log_level

    async def authenticate(
        self, request: web.Request, ws: web.WebSocketResponse, scope: Scope, refusal: str
    ) -> User | None:
        """
        Authenticate a client connection.

        Ingress requests are authenticated by Home Assistant via headers; everything
        else must send `{"type": "auth", "token": ...}` first.

        :param request: The incoming HTTP request.
        :param ws: The prepared WebSocket response.
        :param scope: The scope the user needs.
        :param refusal: The reason a user without the scope is rejected with.
        :return: The user, None when the connection was rejected.
        """
        signed_in = await self.sign_in(request, ws, scope, refusal)
        return signed_in[0] if signed_in else None

    async def sign_in(
        self, request: web.Request, ws: web.WebSocketResponse, scope: Scope, refusal: str
    ) -> tuple[User, dict[str, object]] | None:
        """
        Authenticate a client connection whose auth message says more than its token.

        :param request: The incoming HTTP request.
        :param ws: The prepared WebSocket response.
        :param scope: The scope the user needs.
        :param refusal: The reason a user without the scope is rejected with.
        :return: The user and the auth message, which is empty for an Ingress request as
            that sends none. None when the connection was rejected.
        """
        message: dict[str, object] | None = None
        if is_request_from_ingress_proxy(request):
            user = await get_authenticated_user(request)
        elif (message := await self.read_message(request, ws, "auth")) is None:
            return None
        elif not (token := message.get("token")):
            await self.reject(request, ws, "Auth message without a token")
            return None
        else:
            user = await self.mass.webserver.auth.authenticate_with_token(str(token))
        if user is None:
            await self.reject(request, ws, "Authentication failed")
            return None
        if not is_request_from_ingress(request) and user.username == HOMEASSISTANT_SYSTEM_USER:
            # the token of the Home Assistant system user is only meant to travel over
            # the ingress connection, mirroring the policy of the websocket api
            await self.reject(
                request, ws, "Home Assistant system user not allowed on regular webserver"
            )
            return None
        if not has_scope(user, scope):
            await self.reject(request, ws, refusal)
            return None
        return user, message or {}

    async def read_message(
        self, request: web.Request, ws: web.WebSocketResponse, expected_type: str
    ) -> dict[str, object] | None:
        """Read one json message of the expected type, returning None when it is not."""
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                msg = await ws.receive()
        except TimeoutError:
            await self.reject(request, ws, f"Timeout waiting for the {expected_type} message")
            return None
        if msg.type != WSMsgType.TEXT:
            await self.reject(request, ws, f"Expected a {expected_type} message")
            return None
        try:
            data = json_loads(msg.data)
        except JSON_DECODE_EXCEPTIONS:
            await self.reject(request, ws, f"Invalid JSON in the {expected_type} message")
            return None
        if not isinstance(data, dict) or data.get("type") != expected_type:
            await self.reject(request, ws, f"Expected a {expected_type} message")
            return None
        return data

    async def reject(self, request: web.Request, ws: web.WebSocketResponse, reason: str) -> None:
        """
        Close a connection that may not (or cannot) go on, and log why.

        The reason travels in the close frame, where the client reads it to tell the
        user what went wrong instead of showing a bare disconnect.
        """
        self.logger.log(
            self._log_level, "Rejected %s from %s: %s", self._client, request.remote, reason
        )
        # a close frame carries at most 125 bytes, 2 of which are the status code, and a
        # reason quoting client input can exceed that - which the browser drops entirely.
        # the decode/encode round trip drops a character the cut landed in the middle of,
        # since an invalid utf-8 reason would be rejected just the same.
        message = reason.encode()[:MAX_CLOSE_REASON_BYTES].decode(errors="ignore").encode()
        await ws.close(code=REJECTED_CLOSE_CODE, message=message)
