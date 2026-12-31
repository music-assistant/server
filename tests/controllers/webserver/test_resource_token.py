"""Tests for access tokens that work with one resource of the server only."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import WSMsgType
from music_assistant_models.auth import User, UserRole
from music_assistant_models.errors import InvalidToken

from music_assistant.controllers.room_correction.constants import (
    CAPTURE_ROUTE,
    RECORDINGS_ROUTE_PREFIX,
)
from music_assistant.controllers.streams.live_announcements import LIVE_ANNOUNCEMENT_ROUTE
from music_assistant.controllers.streams.visualizer.relay import RELAY_ROUTE, MilkdropRelay
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.helpers.datetime import utc

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

RESOURCE = "https://ma.example.com/mcp"


@pytest.fixture
async def admin(mass: MusicAssistant) -> User:
    """
    Return an admin of the server.

    :param mass: The server.
    """
    return await mass.webserver.auth.create_user(username="admin", role=UserRole.ADMIN)


@pytest.mark.parametrize("is_long_lived", [True, False])
async def test_the_token_works_with_its_resource_only(
    mass: MusicAssistant, admin: User, is_long_lived: bool
) -> None:
    """
    The caller has to name the resource the token was made for.

    :param is_long_lived: The kind of token.
    """
    auth = mass.webserver.auth
    token = await auth.create_token(admin, "App", is_long_lived, resource=RESOURCE)

    assert await auth.authenticate_with_token(token, RESOURCE) == admin
    assert await auth.authenticate_with_token(token) is None
    assert await auth.authenticate_with_token(token, "https://ma.example.com/other") is None
    # a refusal leaves the token as it is
    assert await auth.authenticate_with_token(token, RESOURCE) == admin


async def test_the_token_is_accepted_by_its_claims_only(mass: MusicAssistant, admin: User) -> None:
    """While the clock is before the issue time its claims do not count, and nothing else does."""
    auth = mass.webserver.auth
    with patch("music_assistant.helpers.jwt_auth.utc", return_value=utc() + timedelta(hours=1)):
        token = await auth.create_token(admin, "App", is_long_lived=True, resource=RESOURCE)
        general_token = await auth.create_token(admin, "Mine", is_long_lived=True)

    assert await auth.authenticate_with_token(token) is None
    assert await auth.authenticate_with_token(token, RESOURCE) is None
    # a token for all of the server is also known by its hash
    assert await auth.authenticate_with_token(general_token) == admin


async def test_a_token_without_a_resource_works_everywhere(
    mass: MusicAssistant, admin: User
) -> None:
    """It holds no claim about a resource, and naming one makes no difference."""
    auth = mass.webserver.auth
    token = await auth.create_token(admin, "App", is_long_lived=True)

    assert "resource" not in auth.jwt_helper.decode_token(token)
    assert await auth.authenticate_with_token(token) == admin
    assert await auth.authenticate_with_token(token, RESOURCE) == admin


async def test_the_token_is_listed_and_revoked_like_any_other(
    mass: MusicAssistant, admin: User
) -> None:
    """The user finds it under its name in the profile and ends the access there."""
    auth = mass.webserver.auth
    token = await auth.create_token(admin, "App", is_long_lived=True, resource=RESOURCE)
    set_current_user(admin)

    (listed,) = await auth.get_user_tokens(admin.user_id)
    assert (listed.name, listed.is_long_lived) == ("App", True)
    await auth.revoke_token(listed.token_id)

    assert await auth.authenticate_with_token(token, RESOURCE) is None


@pytest.mark.parametrize(
    ("method", "path", "accepted"),
    [
        ("POST", "/api", 200),
        ("GET", "/auth/me", 200),
        ("GET", f"{RECORDINGS_ROUTE_PREFIX}/unknown.zip", 404),
    ],
)
async def test_the_http_routes_refuse_the_token(
    mass: MusicAssistant, admin: User, method: str, path: str, accepted: int
) -> None:
    """
    A route that names no resource takes a token for all of the server only.

    :param method: The HTTP method of the route.
    :param path: The path of the route.
    :param accepted: The status for a user who is signed in.
    """
    auth = mass.webserver.auth
    statuses = []
    for resource in (None, RESOURCE):
        token = await auth.create_token(admin, "App", is_long_lived=True, resource=resource)
        async with mass.http_session_no_ssl.request(
            method,
            f"{mass.webserver.internal_base_url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            json={"message_id": "1", "command": "players/all"} if method == "POST" else None,
        ) as response:
            statuses.append(response.status)

    assert statuses == [accepted, 401]


async def test_the_websocket_api_refuses_the_token(mass: MusicAssistant, admin: User) -> None:
    """The auth command answers as for a token that is not valid."""
    auth = mass.webserver.auth
    answers = []
    for resource in (None, RESOURCE):
        token = await auth.create_token(admin, "App", is_long_lived=True, resource=resource)
        async with mass.http_session_no_ssl.ws_connect(
            f"{mass.webserver.internal_base_url}/ws"
        ) as ws:
            await ws.receive_json(timeout=5)  # the server info
            await ws.send_json({"message_id": "1", "command": "auth", "args": {"token": token}})
            answers.append(await _receive_answer(ws))

    assert answers[0]["result"]["authenticated"] is True
    assert answers[1]["error_code"] == InvalidToken.error_code


@pytest.mark.parametrize("path", ["/sendspin", LIVE_ANNOUNCEMENT_ROUTE, CAPTURE_ROUTE, RELAY_ROUTE])
async def test_the_audio_websockets_refuse_the_token(
    mass: MusicAssistant, admin: User, path: str
) -> None:
    """
    A connection that starts with an auth message is closed for this token.

    :param path: The path of the WebSocket route.
    """
    if path == RELAY_ROUTE:
        MilkdropRelay(MagicMock(mass=mass)).setup()
    auth = mass.webserver.auth
    closed = []
    for resource in (None, RESOURCE):
        token = await auth.create_token(admin, "App", is_long_lived=True, resource=resource)
        async with mass.http_session_no_ssl.ws_connect(
            f"{mass.webserver.internal_base_url}{path}"
        ) as ws:
            await ws.send_json({"type": "auth", "token": token})
            try:
                # some routes do not answer a token they accept, but wait for the next message
                message = await ws.receive(timeout=5 if resource else 0.5)
            except TimeoutError:
                closed.append(False)
            else:
                closed.append(message.type is WSMsgType.CLOSE)

    assert closed == [False, True]


async def _receive_answer(ws: Any) -> dict[str, Any]:
    """
    Return the answer to the first command, without the events that come before it.

    :param ws: The WebSocket connection.
    """
    while True:
        message: dict[str, Any] = json.loads((await ws.receive(timeout=5)).data)
        if message.get("message_id") == "1":
            return message
