"""Tests for the lookups behind the Hue Lights Sync Zigbee2MQTT backend."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from aiohttp import web
from hue_entertainment import ZigguratError

from music_assistant.providers.hue_entertainment import zigbee2mqtt
from music_assistant.providers.hue_entertainment.zigbee import ZhaDevice, ZhaLight

if TYPE_CHECKING:
    from aiohttp.test_utils import TestServer

type ServerFactory = Callable[[web.Application], Any]


def z2m_device(
    ieee: str, name: str, *, nwk: int = 0x1A2B, entertainment: bool = True, model: str = "LCL006"
) -> dict[str, Any]:
    """Return a lamp as listed by the extension's ``/devices``."""
    return {"ieee": ieee, "nwk": nwk, "name": name, "model": model, "entertainment": entertainment}


class Extension:
    """The HTTP side of the Zigbee2MQTT extension, serving a configurable lamp list."""

    def __init__(self) -> None:
        """Initialize with no lamps."""
        self.payload: Any = []
        self.status = 200
        self.requests = 0
        self.url = ""

    async def devices(self, _request: web.Request) -> web.Response:
        """Serve the lamp list."""
        self.requests += 1
        if self.status != 200:
            return web.Response(status=self.status)
        return web.json_response(self.payload)


@pytest.fixture
async def extension(aiohttp_server: ServerFactory) -> Extension:
    """Run the extension's HTTP side on a local port."""
    fake = Extension()
    app = web.Application()
    app.router.add_get("/devices", fake.devices)
    server: TestServer = await aiohttp_server(app)
    fake.url = f"ws://{server.host}:{server.port}"
    return fake


@pytest.fixture
async def mass() -> AsyncIterator[Any]:
    """Return the MusicAssistant surface the lookups use: its shared HTTP session."""
    session = aiohttp.ClientSession()
    yield SimpleNamespace(http_session=session)
    await session.close()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("192.168.1.37", "ws://192.168.1.37:9999"),
        (" 192.168.1.37:8899/ ", "ws://192.168.1.37:8899"),
        ("zigbee2mqtt.lan", "ws://zigbee2mqtt.lan:9999"),
        ("ws://192.168.1.37:9999", "ws://192.168.1.37:9999"),
        ("wss://z2m.example.org", "wss://z2m.example.org:9999"),
        ("ws://[fd00::25]", "ws://[fd00::25]:9999"),
    ],
)
def test_normalize_url(value: str, expected: str) -> None:
    """A bare host gets the websocket scheme and the extension's default port."""
    assert zigbee2mqtt.normalize_url(value) == expected


@pytest.mark.parametrize("value", ["", "   ", "http://192.168.1.37", "ws://"])
def test_normalize_url_refuses_what_is_no_websocket_host(value: str) -> None:
    """Nothing to connect to, or another scheme, is refused."""
    with pytest.raises(ValueError, match="Not a websocket address"):
        zigbee2mqtt.normalize_url(value)


async def test_hue_lights_lists_entertainment_lamps_by_name(
    extension: Extension, mass: Any
) -> None:
    """Only lamps with the entertainment cluster are offered, sorted by name, IEEE with colons."""
    extension.payload = [
        z2m_device("0x0017880108d248c4", "liseuse de Thea", nwk=0xB233),
        z2m_device("0x00178801096c2761", "Liseuse de Nina", entertainment=False, model="LTG002"),
        z2m_device("0x001788010490c15c", "Leds de Cuisine", nwk=0xCFC0),
    ]

    lights = await zigbee2mqtt.hue_lights(mass, extension.url)

    assert lights == [
        ZhaLight(ieee="00:17:88:01:04:90:c1:5c", name="Leds de Cuisine"),
        ZhaLight(ieee="00:17:88:01:08:d2:48:c4", name="liseuse de Thea"),
    ]


async def test_stream_info_keeps_the_url_and_gives_every_lamp(
    extension: Extension, mass: Any
) -> None:
    """The stream goes to the extension's URL; every listed lamp is known by its IEEE."""
    extension.payload = [
        z2m_device("0x001788010490c15c", "Leds de Cuisine", nwk=0xCFC0),
        z2m_device("0x00178801096c2761", "Liseuse de Nina", nwk=0x30EA, entertainment=False),
    ]

    url, devices = await zigbee2mqtt.stream_info(mass, extension.url)

    assert url == extension.url
    assert devices == {
        "00:17:88:01:04:90:c1:5c": ZhaDevice(0xCFC0, "Leds de Cuisine"),
        "00:17:88:01:09:6c:27:61": ZhaDevice(0x30EA, "Liseuse de Nina"),
    }


async def test_malformed_lamps_are_skipped(extension: Extension, mass: Any) -> None:
    """Entries without a usable IEEE or network address are left out, the rest is kept."""
    extension.payload = [
        "not a lamp",
        z2m_device("0x1234", "Short IEEE"),
        z2m_device("0x001788010490c15z", "Not hex"),
        {"ieee": "0x001788010490c15c", "nwk": "0xcfc0", "name": "Nwk as text"},
        {"ieee": "0x001788010490c15c", "nwk": True, "name": "Nwk as bool"},
        {"ieee": "0x0017880108d248c4", "nwk": 0xB233, "entertainment": True},
    ]

    lights = await zigbee2mqtt.hue_lights(mass, extension.url)

    assert lights == [ZhaLight(ieee="00:17:88:01:08:d2:48:c4", name="00:17:88:01:08:d2:48:c4")]


@pytest.mark.parametrize(("status", "payload"), [(500, []), (200, {"devices": []})])
async def test_bad_answer_is_a_ziggurat_error(
    extension: Extension, mass: Any, status: int, payload: Any
) -> None:
    """An error status or an answer that is no list is reported as unreachable."""
    extension.status = status
    extension.payload = payload

    with pytest.raises(ZigguratError, match="Zigbee2MQTT extension"):
        await zigbee2mqtt.stream_info(mass, extension.url)


async def test_unreachable_extension_is_a_ziggurat_error(mass: Any) -> None:
    """Nothing listening on the port is reported as unreachable, with where to get the extension."""
    with pytest.raises(ZigguratError, match="Zigbee2MQTT extension") as err:
        await zigbee2mqtt.hue_lights(mass, "ws://127.0.0.1:9")
    assert zigbee2mqtt.EXTENSION_URL in str(err.value)
