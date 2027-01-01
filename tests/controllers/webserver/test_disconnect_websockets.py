"""Tests for closing the live websocket sessions of a revoked token or user."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole

from music_assistant.controllers.webserver.controller import WebserverController

from .conftest import _create_ws_client

if TYPE_CHECKING:
    from aiohttp import ClientWebSocketResponse, web

_USER = User(user_id="user_1", username="listener", role=UserRole.USER)
_OTHER_USER = User(user_id="user_2", username="other", role=UserRole.USER)


async def test_only_the_sessions_of_the_revoked_token_are_closed(
    webserver: WebserverController,
) -> None:
    """
    Test that revoking one token leaves the other sessions of the same user alone.

    :param webserver: WebserverController instance.
    """
    revoked = _create_ws_client(webserver, token_id="token-a", user=_USER, with_handle_task=True)
    other_device = _create_ws_client(
        webserver, token_id="token-b", user=_USER, with_handle_task=True
    )

    webserver.disconnect_websockets_for_token("token-a")
    await asyncio.sleep(0)

    assert revoked._handle_task is not None
    assert revoked._handle_task.cancelled()
    assert other_device._handle_task is not None
    assert not other_device._handle_task.cancelled()


async def test_a_session_without_a_token_survives_a_token_revocation(
    webserver: WebserverController,
) -> None:
    """
    Test that a session holding no token is not caught by a token revocation.

    An Ingress session authenticates without a token, so it carries a user but no token id.

    :param webserver: WebserverController instance.
    """
    ingress = _create_ws_client(webserver, user=_USER, with_handle_task=True)

    webserver.disconnect_websockets_for_token("token-a")
    await asyncio.sleep(0)

    assert ingress._handle_task is not None
    assert not ingress._handle_task.cancelled()


async def test_every_session_of_a_user_is_closed(webserver: WebserverController) -> None:
    """
    Test that all sessions of a user are closed regardless of the token they hold.

    :param webserver: WebserverController instance.
    """
    phone = _create_ws_client(webserver, token_id="token-a", user=_USER, with_handle_task=True)
    laptop = _create_ws_client(webserver, token_id="token-b", user=_USER, with_handle_task=True)
    stranger = _create_ws_client(
        webserver, token_id="token-c", user=_OTHER_USER, with_handle_task=True
    )
    anonymous = _create_ws_client(webserver, with_handle_task=True)

    webserver.disconnect_websockets_for_user(_USER.user_id)
    await asyncio.sleep(0)

    assert phone._handle_task is not None
    assert phone._handle_task.cancelled()
    assert laptop._handle_task is not None
    assert laptop._handle_task.cancelled()
    assert stranger._handle_task is not None
    assert not stranger._handle_task.cancelled()
    assert anonymous._handle_task is not None
    assert not anonymous._handle_task.cancelled()


async def test_forwarded_sendspin_connections_of_a_user_are_closed(
    webserver: WebserverController,
) -> None:
    """
    Test that the Sendspin connections forwarded for a user are closed, and no other user's.

    The Ingress connection has no token and tells nothing about its API connections.

    :param webserver: WebserverController instance.
    """
    direct, ingress, stranger, remote = (_forwarded_ws(port) for port in range(50001, 50005))
    with (
        webserver.forwarded_sendspin_connection(
            direct, lambda _client: True, user_id=_USER.user_id, token_id="token-a"
        ),
        webserver.forwarded_sendspin_connection(ingress, user_id=_USER.user_id),
        webserver.forwarded_sendspin_connection(
            stranger, lambda _client: True, user_id=_OTHER_USER.user_id, token_id="token-b"
        ),
        webserver.forwarded_sendspin_connection(remote, lambda _client: True),
    ):
        webserver.disconnect_websockets_for_user(_USER.user_id)
        await asyncio.sleep(0)

    assert direct.closed
    assert ingress.closed
    assert not stranger.closed
    assert not remote.closed


async def test_only_the_forwarded_sendspin_connection_of_the_revoked_token_is_closed(
    webserver: WebserverController,
) -> None:
    """
    Test that a token revocation leaves the user's other forwarded Sendspin connections alone.

    :param webserver: WebserverController instance.
    """
    revoked, other_device, ingress = (_forwarded_ws(port) for port in range(50001, 50004))
    with (
        webserver.forwarded_sendspin_connection(
            revoked, lambda _client: True, user_id=_USER.user_id, token_id="token-a"
        ),
        webserver.forwarded_sendspin_connection(
            other_device, lambda _client: True, user_id=_USER.user_id, token_id="token-b"
        ),
        webserver.forwarded_sendspin_connection(
            ingress, lambda _client: True, user_id=_USER.user_id
        ),
    ):
        webserver.disconnect_websockets_for_token("token-a")
        await asyncio.sleep(0)

    assert revoked.closed
    assert not other_device.closed
    assert not ingress.closed


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda webserver: webserver.disconnect_websockets_for_token("token-a"), {"phone"}),
        (
            lambda webserver: webserver.disconnect_websockets_for_user("user_1"),
            {"phone", "laptop", "ingress"},
        ),
        (
            lambda webserver: webserver.update_active_user(_user_1(["bedroom"])),
            {"phone", "laptop", "ingress"},
        ),
        (
            lambda webserver: webserver.update_active_user(_user_1(["bedroom", "kitchen"], "New")),
            set(),
        ),
    ],
    ids=["token revoked", "user disconnected", "other players", "only another name"],
)
async def test_a_route_connection_ends_with_the_access_it_had(
    webserver: WebserverController,
    change: Callable[[WebserverController], None],
    expected: set[str],
) -> None:
    """
    Test which connections to a route outside the API are closed when access changes.

    :param webserver: WebserverController instance.
    :param change: What happens to the access.
    :param expected: The connections that are to be closed.
    """
    connections = {name: _route_ws() for name in ("phone", "laptop", "ingress", "stranger")}
    with (
        webserver.route_connection(
            connections["phone"], _user_1(["kitchen", "bedroom"]), "token-a"
        ),
        webserver.route_connection(
            connections["laptop"], _user_1(["kitchen", "bedroom"]), "token-b"
        ),
        webserver.route_connection(connections["ingress"], _user_1(["kitchen", "bedroom"])),
        webserver.route_connection(connections["stranger"], _OTHER_USER, "token-c"),
    ):
        change(webserver)
        await asyncio.sleep(0)

    assert {name for name, ws in connections.items() if ws.closed} == expected
    assert not webserver._route_connections


def test_forwarded_connection_without_an_api_connection_check_binds_nothing(
    webserver: WebserverController,
) -> None:
    """
    Test that a player is bound to no session when nothing tells which sessions are its own.

    :param webserver: WebserverController instance.
    """
    session = _create_ws_client(webserver, user=_USER)

    with webserver.forwarded_sendspin_connection(_forwarded_ws(50001), user_id=_USER.user_id):
        webserver.bind_forwarded_sendspin_player(("127.0.0.1", 50001), "player-a")
        webserver.bind_own_sendspin_player(session)

    assert session._sendspin_player_id is None


def _user_1(player_filter: list[str], display_name: str | None = None) -> User:
    """Return the user the closed connections belong to, limited to the given players."""
    return User(
        user_id="user_1",
        username="listener",
        role=UserRole.USER,
        display_name=display_name,
        player_filter=player_filter,
    )


def _route_ws() -> web.WebSocketResponse:
    """Build an open connection of a client to a route outside the API."""
    ws = MagicMock(closed=False)
    ws.close = AsyncMock(side_effect=lambda: setattr(ws, "closed", True))
    return cast("web.WebSocketResponse", ws)


def _forwarded_ws(port: int) -> ClientWebSocketResponse:
    """
    Build an open connection of the webserver to the Sendspin server.

    :param port: The local port the connection was dialed from.
    """
    forwarded_ws = MagicMock(closed=False)
    forwarded_ws.get_extra_info.side_effect = {"sockname": ("127.0.0.1", port)}.get
    forwarded_ws.close = AsyncMock(side_effect=lambda: setattr(forwarded_ws, "closed", True))
    return cast("ClientWebSocketResponse", forwarded_ws)
