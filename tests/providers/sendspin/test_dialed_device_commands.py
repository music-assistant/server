"""Tests that a command from a device the Sendspin server dialed is not handled as a user."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest
from aiohttp.test_utils import unused_port
from aiosendspin.client import ClientListener, SendspinClient
from aiosendspin.models.controller import ControllerStatePayload
from aiosendspin.models.types import MediaCommand, Roles
from aiosendspin.noise.keys import Identity
from aiosendspin.noise.trust_store import InMemoryClientPairingStore, InMemoryServerPairingStore
from aiosendspin.server import GroupEvent, SendspinGroup, SendspinServer
from aiosendspin.server.roles import ControllerGroupRole, ControllerPauseEvent
from music_assistant_models.auth import User, UserRole

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)

if TYPE_CHECKING:
    from aiosendspin.models.core import ServerStatePayload

type Dial = Callable[[SendspinServer, str, str], object]


@pytest.mark.parametrize(
    "dial",
    [
        # approving or pairing a device dials it
        pytest.param(lambda server, url, _device_id: server.connect_to_client(url), id="dial"),
        # playing to a device another server took over asks it back
        pytest.param(
            lambda server, _url, device_id: server.request_client_playback_connection(device_id),
            id="playback_reclaim",
        ),
    ],
)
async def test_a_button_press_on_a_dialed_device_does_not_carry_the_user_who_dialed_it(
    dial: Dial,
) -> None:
    """A press on the device is handled as the server, not as the user whose command dialed it."""
    senders = await _press_pause_on_a_device_dialed_within_a_user_command(dial)

    assert senders == [None]


async def _press_pause_on_a_device_dialed_within_a_user_command(dial: Dial) -> list[User | None]:
    """
    Dial a device within the command of a user, then press pause on the device.

    Return the user the server handled each pause as.

    :param dial: Starts the connection to the device, given the server, its URL and its id.
    """
    port = unused_port()
    url = f"ws://127.0.0.1:{port}/sendspin"
    identity = Identity.generate()
    device = SendspinClient(
        identity, "Device", [Roles.CONTROLLER], pairing_store=InMemoryClientPairingStore()
    )
    await device.set_unpaired_access(enabled=True)
    pause_offered = asyncio.Event()

    def on_controller_state(state: ServerStatePayload | None) -> None:
        controller = state.controller if state is not None else None
        if (
            isinstance(controller, ControllerStatePayload)
            and MediaCommand.PAUSE in controller.supported_commands
        ):
            pause_offered.set()

    device.add_controller_state_listener(on_controller_state)
    listener = ClientListener(
        identity.peer_id, device.attach_websocket, port=port, host="127.0.0.1", advertise_mdns=False
    )
    server = SendspinServer(
        asyncio.get_running_loop(),
        Identity.generate(),
        "test",
        pairing_store=InMemoryServerPairingStore(),
    )
    await server.approve_unpaired(identity.peer_id, approved_roles=frozenset())
    # a device the server knows, as one that refused it or that another server took over
    server.get_or_create_client(identity.peer_id)
    server.register_client_url(identity.peer_id, url)
    senders: list[User | None] = []
    paused = asyncio.Event()

    def on_group_event(_group: SendspinGroup, event: GroupEvent) -> None:
        if isinstance(event, ControllerPauseEvent):
            senders.append(get_current_user())
            paused.set()

    await listener.start()
    try:
        with user_auth_context(User(user_id="user-a", username="a", role=UserRole.USER)):
            dial(server, url, identity.peer_id)
        async with asyncio.timeout(5):
            group, controller = await _wait_for_controller(server, identity.peer_id)
            group.add_event_listener(on_group_event)
            controller.set_supported_commands([MediaCommand.PAUSE])
            await pause_offered.wait()
            await device.send_group_command(MediaCommand.PAUSE)
            await paused.wait()
    finally:
        await device.disconnect()
        server.disconnect_from_client(url)
        await server.close()
        await listener.stop()
    return senders


async def _wait_for_controller(
    server: SendspinServer, device_id: str
) -> tuple[SendspinGroup, ControllerGroupRole]:
    """
    Wait until the device is connected with its controller role.

    Return the group of the device and the controller role of that group.

    :param server: The server the device connects to.
    :param device_id: The id of the device.
    """
    while True:
        client = server.get_client(device_id)
        if client is not None and client.is_connected:
            controller = client.group.group_role("controller")
            if isinstance(controller, ControllerGroupRole):
                return client.group, controller
        await asyncio.sleep(0.01)
