"""
Lookups for streaming to Hue lamps on Zigbee2MQTT, through its Hue entertainment extension.

The extension is installed by the user in Zigbee2MQTT (see ``EXTENSION_URL``); the
hue-entertainment library reads its lamp list and streams to it like to Ziggurat. This module
only turns that list into the lamps and devices the setup flow and the Zigbee target use.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from hue_entertainment import Zigbee2MqttLight, ZigguratError
from hue_entertainment.zigbee.zigbee2mqtt import EXTENSION_URL, list_lights, normalize_url

from .zigbee import ZhaDevice, ZhaLight

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

__all__ = ["EXTENSION_URL", "hue_lights", "normalize_url", "stream_info"]


async def hue_lights(mass: MusicAssistant, url: str) -> list[ZhaLight]:
    """
    Return the Hue lamps on Zigbee2MQTT that support entertainment streaming, sorted by name.

    :param mass: The MusicAssistant instance.
    :param url: Websocket URL of the extension.
    :raises ZigguratError: When the extension can not be reached or answers garbage.
    """
    return [
        ZhaLight(ieee=light.ieee, name=light.name)
        for light in await _lights(mass, url)
        if light.entertainment
    ]


async def stream_info(mass: MusicAssistant, url: str) -> tuple[str, dict[str, ZhaDevice]]:
    """
    Return the websocket URL to stream to and the Hue lamps on Zigbee2MQTT by IEEE.

    :param mass: The MusicAssistant instance.
    :param url: Websocket URL of the extension.
    :raises ZigguratError: When the extension can not be reached or answers garbage.
    """
    devices = {light.ieee: ZhaDevice(light.nwk, light.name) for light in await _lights(mass, url)}
    return url, devices


async def _lights(mass: MusicAssistant, url: str) -> list[Zigbee2MqttLight]:
    """Return the extension's lamp list; a failure says how to install the extension."""
    try:
        return await list_lights(url, session=mass.http_session)
    except ZigguratError as err:
        msg = (
            f"{err}. Check that the Hue entertainment extension is installed in Zigbee2MQTT, "
            f"that Zigbee2MQTT was restarted since, and that port 9999 is reachable: "
            f"{EXTENSION_URL}"
        )
        raise ZigguratError(msg) from err
