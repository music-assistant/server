"""Tests for telling the webserver which client connected, so it can bind a forwarded player."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from aiosendspin.models.core import ClientHelloMessage, ClientHelloPayload
from aiosendspin.noise.keys import Identity
from aiosendspin.noise.trust_store import InMemoryServerPairingStore
from aiosendspin.server import ClientConnectedEvent, SendspinEvent, SendspinServer

from .test_held_elsewhere import _HeldServerApi, _make_provider

# the socket address a client connected to the Sendspin server from
_CONNECTED_FROM = ("127.0.0.1", 50123)


def _connection(*, server_initiated: bool) -> Any:
    """
    Return the connection of a Sendspin client.

    :param server_initiated: Whether the server dialed the client, instead of the other way.
    """
    websocket = SimpleNamespace(get_extra_info={"peername": _CONNECTED_FROM}.get)
    return SimpleNamespace(is_server_initiated=server_initiated, websocket_connection=websocket)


def _connect(api: _HeldServerApi) -> Mock:
    """Signal a connect of the client of the given server and return the webserver."""
    provider, _player = _make_provider(api)
    webserver = Mock()
    cast("Any", provider.mass).webserver = webserver
    provider.event_cb(cast("SendspinServer", None), ClientConnectedEvent("c1"))
    return webserver


async def test_a_client_that_connected_itself_is_reported_to_the_webserver() -> None:
    """The webserver learns the id of a client and the address it connected from."""
    api = _HeldServerApi()
    api._client.connection = _connection(server_initiated=False)

    webserver = _connect(api)

    webserver.bind_forwarded_sendspin_player.assert_called_once_with(_CONNECTED_FROM, "c1")


@pytest.mark.parametrize(
    "client",
    [
        SimpleNamespace(connection_security=None, connection=_connection(server_initiated=True)),
        SimpleNamespace(connection_security=None, connection=None),
        None,
    ],
    ids=["dialed_by_the_server", "no_connection", "unknown_client"],
)
async def test_a_client_that_did_not_connect_itself_is_not_reported(client: Any) -> None:
    """Only a client that dialed this server can have come in through the webserver."""
    api = _HeldServerApi()
    api._client = client

    webserver = _connect(api)

    webserver.bind_forwarded_sendspin_player.assert_not_called()


async def test_a_client_is_reported_with_the_address_it_dialed_the_server_from() -> None:
    """Over a real connection the webserver gets the address the client dialed the server from."""
    server = SendspinServer(
        asyncio.get_running_loop(),
        Identity.generate(),
        "test",
        pairing_store=InMemoryServerPairingStore(),
        allow_unencrypted=True,
    )
    provider, _player = _make_provider(cast("_HeldServerApi", server))
    webserver = Mock()
    cast("Any", provider.mass).webserver = webserver
    connected = asyncio.Event()

    def _on_event(server: SendspinServer, event: SendspinEvent) -> None:
        if isinstance(event, ClientConnectedEvent):
            provider.event_cb(server, event)
            connected.set()

    server.add_event_listener(_on_event)
    app = web.Application()
    app.router.add_get("/sendspin", server.on_client_connect)
    hello = ClientHelloMessage(
        payload=ClientHelloPayload(client_id="c1", name="Den", version=1, supported_roles=[])
    )
    try:
        async with (
            TestServer(app) as sendspin_server,
            ClientSession() as session,
            session.ws_connect(sendspin_server.make_url("/sendspin")) as client,
        ):
            await client.send_str(hello.to_json())
            await asyncio.wait_for(connected.wait(), 5)
            dialed_from = client.get_extra_info("sockname")
    finally:
        await server.close()

    (connected_from, client_id), _ = webserver.bind_forwarded_sendspin_player.call_args
    assert (tuple(connected_from[:2]), client_id) == (tuple(dialed_from[:2]), "c1")
