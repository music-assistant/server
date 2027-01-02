"""Search for LIFX lights on the networks the user's devices are on."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from lifx_entertainment import LifxTransport, discover_devices

from .constants import DISCOVERY_TIMEOUT_S

if TYPE_CHECKING:
    from lifx_entertainment import LifxDevice

    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)


async def discover_lights(mass: MusicAssistant, hosts: list[str]) -> list[LifxDevice]:
    """
    Search for LIFX lights on every network they can be on, sorted by label.

    :param mass: The MusicAssistant instance.
    :param hosts: Addresses of lights to ask directly, which can be on any other network.
    """
    source_ips = await mass.streams.get_source_ips()
    if not source_ips:
        source_ips = ["0.0.0.0"]  # noqa: S104 - lets the OS pick the network
    searches = [_search_network(source_ip) for source_ip in source_ips]
    if hosts:
        # the library sends to one address besides the hosts, normally the broadcast address
        first_host, *other_hosts = hosts
        searches.append(
            discover_devices(timeout=DISCOVERY_TIMEOUT_S, broadcast=first_host, hosts=other_hosts)
        )
    found = await asyncio.gather(*searches)
    lights = {light.serial: light for lights in found for light in lights}
    return sorted(lights.values(), key=lambda light: (light.label.lower(), light.serial))


async def _search_network(source_ip: str) -> list[LifxDevice]:
    """
    Search for the lights that hear a broadcast on one network.

    :param source_ip: Address of this host on the network.
    """
    transport = LifxTransport()
    try:
        # a broadcast leaves on the network of the address it is sent from
        await transport.open((source_ip, 0))
        return await discover_devices(transport, timeout=DISCOVERY_TIMEOUT_S)
    except OSError as err:
        LOGGER.debug("Could not search for LIFX lights from %s: %s", source_ip, err)
        return []
    finally:
        transport.close()
