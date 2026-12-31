"""Tests for the setting that picks the network of the players."""

from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import ifaddr
import pytest

from music_assistant.constants import CONF_BIND_IP

from .conftest import setup_streams

if TYPE_CHECKING:
    from music_assistant.controllers.streams.controller import StreamsController
    from music_assistant.mass import MusicAssistant

LAN_IP = "192.168.1.10"
SECOND_LAN_IP = "192.168.20.10"
DOCKER_IP = "172.17.0.1"


@pytest.mark.parametrize(
    ("local_ips", "advanced"), [((LAN_IP,), True), ((LAN_IP, SECOND_LAN_IP), False)]
)
async def test_the_choice_is_offered_to_a_server_on_more_than_one_network(
    streams_controller: StreamsController, local_ips: tuple[str, ...], advanced: bool
) -> None:
    """
    The networks are listed by name, and only a server on several of them asks for a choice.

    :param streams_controller: The streams controller.
    :param local_ips: The addresses of this host on the local networks.
    :param advanced: Whether the setting is one of the advanced settings.
    """
    adapters = [
        ifaddr.Adapter("docker0", "docker0", [ifaddr.IP(DOCKER_IP, 16, "docker0")]),
        *(
            ifaddr.Adapter(f"eth{index}", f"eth{index}", [ifaddr.IP(ip, 24, f"eth{index}")])
            for index, ip in enumerate(local_ips)
        ),
    ]
    module = "music_assistant.controllers.streams.controller"
    with ExitStack() as stack:
        for name, addresses in (
            ("get_publish_ip_candidates", local_ips),
            ("get_ip_addresses", (DOCKER_IP, *local_ips)),
        ):
            stack.enter_context(patch(f"{module}.{name}", AsyncMock(return_value=addresses)))
        stack.enter_context(
            patch("music_assistant.helpers.util.ifaddr.get_adapters", return_value=adapters)
        )
        entries = {entry.key: entry for entry in await streams_controller.get_config_entries()}

    entry = entries[CONF_BIND_IP]
    assert entry.advanced is advanced
    assert [(option.value, option.title) for option in entry.options] == [
        ("0.0.0.0", None),
        *((ip, f"{ip} (eth{index})") for index, ip in enumerate(local_ips)),
        (DOCKER_IP, f"{DOCKER_IP} (docker0)"),
        ("all", None),
    ]


@pytest.mark.parametrize(("choice", "all_networks"), [("all", True), ("0.0.0.0", False)])
async def test_all_networks_binds_to_every_interface(
    streams_controller: StreamsController,
    mass_minimal: MusicAssistant,
    streamserver_fallback: AsyncMock,
    choice: str,
    all_networks: bool,
) -> None:
    """
    Including the networks of Docker and VPNs changes the search, not where the server runs.

    :param streams_controller: The streams controller.
    :param mass_minimal: Minimal MusicAssistant instance.
    :param streamserver_fallback: The setup call of the stream server.
    :param choice: The stored choice of the user.
    :param all_networks: Whether the networks of Docker and VPNs are included.
    """
    await setup_streams(streams_controller, mass_minimal, bind_ip=choice)

    assert (setup_call := streamserver_fallback.await_args) is not None
    assert setup_call.kwargs["bind_ip"] == "0.0.0.0"
    assert streams_controller.bind_ip == "0.0.0.0"
    assert streams_controller.use_all_networks is all_networks
