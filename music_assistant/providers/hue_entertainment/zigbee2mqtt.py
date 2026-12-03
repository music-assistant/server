"""
Lookups for streaming to Hue lamps on Zigbee2MQTT, through its Hue entertainment extension.

The extension runs inside Zigbee2MQTT and speaks the same websocket protocol as Ziggurat, so
the lib's Zigbee session streams to it unchanged. It also lists the Hue lamps over HTTP on the
same port, with their current network address.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from hue_entertainment.zigbee import ZigguratError

from .zigbee import ZhaDevice, ZhaLight

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

DEFAULT_PORT: Final[int] = 9999

_REQUEST_TIMEOUT_S: Final[float] = 10.0
_IEEE_HEX_DIGITS: Final[int] = 16


def normalize_url(value: str) -> str:
    """
    Return the websocket URL of the extension for what the user entered.

    A bare host or host:port gets the ``ws://`` scheme and the default port.

    :param value: A host, host:port or ws(s):// URL.
    :raises ValueError: When no host can be read from the value.
    """
    text = value.strip()
    if "://" not in text:
        text = f"ws://{text}"
    parts = urlsplit(text)
    if parts.scheme not in ("ws", "wss") or not parts.hostname:
        msg = f"Not a websocket address: {value}"
        raise ValueError(msg)
    if parts.port is None:
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        parts = parts._replace(netloc=f"{host}:{DEFAULT_PORT}")
    return parts._replace(path="", query="", fragment="").geturl()


async def hue_lights(mass: MusicAssistant, url: str) -> list[ZhaLight]:
    """
    Return the Hue lamps on Zigbee2MQTT that support entertainment streaming, sorted by name.

    :param mass: The MusicAssistant instance.
    :param url: Websocket URL of the extension.
    :raises ZigguratError: When the extension can not be reached or answers garbage.
    """
    lights = [
        ZhaLight(ieee=ieee, name=name)
        for ieee, (_nwk, name, entertainment) in (await _devices(mass, url)).items()
        if entertainment
    ]
    return sorted(lights, key=lambda light: light.name.casefold())


async def stream_info(mass: MusicAssistant, url: str) -> tuple[str, dict[str, ZhaDevice]]:
    """
    Return the websocket URL to stream to and the Hue lamps on Zigbee2MQTT by IEEE.

    :param mass: The MusicAssistant instance.
    :param url: Websocket URL of the extension.
    :raises ZigguratError: When the extension can not be reached or answers garbage.
    """
    devices = {
        ieee: ZhaDevice(nwk, name)
        for ieee, (nwk, name, _ent) in (await _devices(mass, url)).items()
    }
    return url, devices


async def _devices(mass: MusicAssistant, url: str) -> dict[str, tuple[int, str, bool]]:
    """Return (nwk, name, has entertainment) of each Hue lamp the extension lists, by IEEE."""
    try:
        async with asyncio.timeout(_REQUEST_TIMEOUT_S):
            async with mass.http_session.get(_devices_url(url)) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)
    except (OSError, TimeoutError, ValueError) as err:
        msg = f"Cannot reach the Zigbee2MQTT extension at {url}: {err or type(err).__name__}"
        raise ZigguratError(msg) from err
    except Exception as err:
        msg = f"Cannot read the lamps from the Zigbee2MQTT extension at {url}: {err}"
        raise ZigguratError(msg) from err
    if not isinstance(payload, list):
        msg = f"Unexpected answer from the Zigbee2MQTT extension at {url}"
        raise ZigguratError(msg)
    devices: dict[str, tuple[int, str, bool]] = {}
    for device in payload:
        parsed = _parse_device(device)
        if parsed is not None:
            ieee, nwk, name, entertainment = parsed
            devices[ieee] = (nwk, name, entertainment)
    return devices


def _devices_url(url: str) -> str:
    """Return the HTTP address of the extension's lamp list for its websocket URL."""
    parts = urlsplit(url)
    scheme = "https" if parts.scheme == "wss" else "http"
    return parts._replace(scheme=scheme, path="/devices", query="", fragment="").geturl()


def _parse_device(device: Any) -> tuple[str, int, str, bool] | None:
    """Return (ieee, nwk, name, has entertainment) of a listed lamp, or None when malformed."""
    if not isinstance(device, dict):
        return None
    ieee = _format_ieee(device.get("ieee"))
    nwk = device.get("nwk")
    if ieee is None or not isinstance(nwk, int) or isinstance(nwk, bool):
        return None
    name = str(device.get("name") or ieee)
    return ieee, nwk, name, bool(device.get("entertainment"))


def _format_ieee(value: Any) -> str | None:
    """Return Zigbee2MQTT's "0x0017880108d2375c" as "00:17:88:01:08:d2:37:5c", or None."""
    if not isinstance(value, str):
        return None
    digits = value.lower().removeprefix("0x").replace(":", "")
    if len(digits) != _IEEE_HEX_DIGITS or any(char not in "0123456789abcdef" for char in digits):
        return None
    return ":".join(digits[i : i + 2] for i in range(0, _IEEE_HEX_DIGITS, 2))
