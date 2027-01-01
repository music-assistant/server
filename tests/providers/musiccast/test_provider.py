"""Tests for MusicCast device discovery and player registration."""

import asyncio
from ipaddress import ip_address
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError
from aiomusiccast.exceptions import MusicCastConnectionException
from async_upnp_client.utils import CaseInsensitiveDict
from zeroconf import IPVersion, ServiceStateChange

from music_assistant.helpers.upnp import AVTransport
from music_assistant.helpers.util import format_ip_for_url
from music_assistant.providers.musiccast import provider as provider_module
from music_assistant.providers.musiccast.constants import MC_DEVICE_INFO_ENDPOINT
from music_assistant.providers.musiccast.player import MusicCastPlayer

from .conftest import (
    DESCRIPTION_GEN2,
    FakeMusicCastDevice,
    MusicCastNetwork,
    description_url_gen2,
)

NEW_IP_B = "192.168.1.21"
SEARCH_TARGET = "urn:schemas-upnp-org:device:MediaRenderer:2"
DESCRIPTION_URL_GEN3 = "http://192.168.1.30:16500/b5a8.xml"
DESCRIPTION_GEN3 = """<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaRenderer:2</deviceType>
    <serviceList>
      <service>
        <serviceType>urn:schemas-upnp-org:service:AVTransport:2</serviceType>
        <controlURL>/AVTransport/b5a8/control.xml</controlURL>
      </service>
    </serviceList>
  </device>
</root>"""


class _DiscoveredDevice(FakeMusicCastDevice):
    """Device receiver B announces under a new IP."""

    def __init__(self, client: Any, ip: str, upnp_description: str) -> None:
        super().__init__(ip, "B", upnp_description)


class _SsdpDevice(FakeMusicCastDevice):
    """Device C, which announces its UPnP description only via SSDP."""

    def __init__(self, client: Any, ip: str, upnp_description: str) -> None:
        super().__init__(ip, "C", upnp_description)


@pytest.fixture
def moved_receiver(network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch) -> None:
    """Receiver B answers under a new IP."""
    monkeypatch.setattr(provider_module, "MusicCastDevice", _DiscoveredDevice)
    network.http.serve_device(NEW_IP_B, "B", description_url_gen2(NEW_IP_B), DESCRIPTION_GEN2)


@pytest.mark.usefixtures("moved_receiver")
@pytest.mark.parametrize(
    ("fail_fetch", "expected_ips"),
    [
        pytest.param(False, ["192.168.1.10", "192.168.1.21"], id="replaced"),
        pytest.param(True, ["192.168.1.10", "192.168.1.20"], id="setup-failed"),
    ],
)
async def test_rediscovery_keeps_one_device_per_receiver(
    network: MusicCastNetwork,
    monkeypatch: pytest.MonkeyPatch,
    fail_fetch: bool,
    expected_ips: list[str],
) -> None:
    """A rediscovered receiver replaces its stale device, a failed setup keeps it."""
    monkeypatch.setattr(_DiscoveredDevice, "fail_fetch", fail_fetch)
    monkeypatch.setattr(MusicCastPlayer, "setup", AsyncMock())
    network.player("B___main")._attr_available = False

    await network.provider._device_discovered(
        device_id="B",
        device_ip=NEW_IP_B,
        description_url=description_url_gen2(NEW_IP_B),
    )

    assert [
        physical_device.device.ip
        for physical_device in network.provider.mc_controller.physical_devices
    ] == expected_ips


async def test_discovery_attaches_a_zone_enabled_again(
    network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-enabled zone of a known device is attached again; the attached zones are left alone."""
    setup = AsyncMock()
    monkeypatch.setattr(MusicCastPlayer, "setup", setup)
    disabled = network.registry.pop("B___zone2")

    await network.provider.discover_players()

    network.mass.players.register.assert_called_once()
    setup.assert_awaited_once()
    player = network.registry["B___zone2"]
    assert player is not disabled
    assert player.physical_device is network.provider.musiccast_player_helpers["B"].physical_device
    assert network.player("B___zone2") is player

    await network.provider.discover_players()

    network.mass.players.register.assert_called_once()


async def test_discovery_leaves_a_disabled_zone_alone(
    network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zone whose player is disabled is neither set up nor attached by a discovery."""
    setup = AsyncMock()
    monkeypatch.setattr(MusicCastPlayer, "setup", setup)
    network.registry.pop("B___zone2")
    network.disabled.add("B___zone2")

    await network.provider.discover_players()

    setup.assert_not_awaited()
    network.mass.players.register.assert_not_called()


async def test_player_enabled_while_receiver_unreachable(
    network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A main re-enabled while its receiver is unreachable still gets attached."""
    monkeypatch.setattr(
        AVTransport, "get_media_info", AsyncMock(side_effect=ClientError("unreachable"))
    )
    device = network.player("B___main").physical_device.device
    monkeypatch.setattr(
        device,
        "request_json",
        AsyncMock(side_effect=MusicCastConnectionException),
        raising=False,
    )
    network.registry.pop("B___main")

    await network.provider.discover_players()

    assert network.registry["B___main"].physical_device.device is device


@pytest.mark.usefixtures("moved_receiver")
async def test_rediscovery_with_failing_zone_keeps_registrations(
    network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zone failing to set up on rediscovery leaves all players on the previous device."""

    async def setup(player: MusicCastPlayer) -> None:
        if player.zone_device.zone_name == "zone2":
            raise RuntimeError("zone2 setup failed")

    monkeypatch.setattr(MusicCastPlayer, "setup", setup)
    previous_device = network.player("B___main").physical_device
    network.player("B___main")._attr_available = False

    with pytest.raises(RuntimeError):
        await network.provider._device_discovered(
            device_id="B",
            device_ip=NEW_IP_B,
            description_url=description_url_gen2(NEW_IP_B),
        )

    assert network.registry["B___main"].physical_device is previous_device
    assert [
        physical_device.device.ip
        for physical_device in network.provider.mc_controller.physical_devices
    ] == ["192.168.1.10", "192.168.1.20"]


@pytest.mark.usefixtures("moved_receiver")
async def test_player_enabled_during_rediscovery(
    network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rediscovery while a re-enabled zone sets up leaves the zone on the new device."""
    release_first_setup = asyncio.Event()
    setups: list[MusicCastPlayer] = []

    async def setup(player: MusicCastPlayer) -> None:
        setups.append(player)
        if len(setups) == 1:
            await release_first_setup.wait()

    monkeypatch.setattr(MusicCastPlayer, "setup", setup)
    network.registry.pop("B___zone2")
    network.player("B___main")._attr_available = False

    discovery = asyncio.ensure_future(network.provider.discover_players())
    await asyncio.sleep(0)
    rediscovery = asyncio.ensure_future(
        network.provider._device_discovered(
            device_id="B",
            device_ip=NEW_IP_B,
            description_url=description_url_gen2(NEW_IP_B),
        )
    )
    await asyncio.sleep(0.01)
    release_first_setup.set()
    await asyncio.gather(rediscovery, discovery, *network.tasks)

    physical_device = network.provider.musiccast_player_helpers["B"].physical_device
    assert physical_device.device.ip == "192.168.1.21"
    assert network.registry["B___zone2"].physical_device is physical_device


@pytest.mark.parametrize(
    "removed_zones",
    [
        pytest.param(["main"], id="main"),
        pytest.param(["zone2"], id="zone2"),
        pytest.param(["main", "zone2", "zone3"], id="all-zones"),
    ],
)
async def test_removed_player_found_again_as_new_player(
    network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch, removed_zones: list[str]
) -> None:
    """A removed zone of a receiver still on the network is registered anew on its next discovery."""
    monkeypatch.setattr(provider_module, "MusicCastDevice", _DiscoveredDevice)
    monkeypatch.setattr(MusicCastPlayer, "setup", AsyncMock())
    previous_device = network.player("B___main").physical_device
    removed = {zone: network.registry.pop(f"B___{zone}") for zone in removed_zones}
    for player in removed.values():
        await player.on_remove()
    # the other zones keep the device until the receiver is set up again, a receiver without
    # a zone in use lets go of it right away
    in_use = len(removed) < 3
    assert (previous_device in network.provider.mc_controller.physical_devices) is in_use
    assert ("B" in network.provider.musiccast_player_helpers) is in_use
    assert all(
        player.physical_device is previous_device
        for player_id, player in network.registry.items()
        if player_id.startswith("B___")
    )

    await network.provider._device_discovered(
        device_id="B",
        device_ip="192.168.1.20",
        description_url=description_url_gen2("192.168.1.20"),
    )

    physical_device = network.provider.musiccast_player_helpers["B"].physical_device
    assert physical_device is not previous_device
    for zone in ("main", "zone2", "zone3"):
        assert network.registry[f"B___{zone}"].physical_device is physical_device
    for zone, player in removed.items():
        assert network.registry[f"B___{zone}"] is not player
    assert network.provider.mc_controller.physical_devices == [
        network.provider.musiccast_player_helpers["A"].physical_device,
        physical_device,
    ]


async def test_ssdp_discovery_sets_up_device_with_announced_description(
    network: MusicCastNetwork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device found via SSDP plays on the AVTransport of its description."""
    monkeypatch.setattr(provider_module, "MusicCastDevice", _SsdpDevice)
    monkeypatch.setattr(MusicCastPlayer, "setup", AsyncMock())
    network.http.serve_device("192.168.1.30", "C", DESCRIPTION_URL_GEN3, DESCRIPTION_GEN3)

    await network.provider.on_upnp_service_discovered(
        SEARCH_TARGET, CaseInsensitiveDict(location=DESCRIPTION_URL_GEN3)
    )

    player = network.registry["C___main"]
    assert (
        player.physical_device.avt_control_url
        == "http://192.168.1.30:16500/AVTransport/b5a8/control.xml"
    )


@pytest.mark.parametrize(
    ("ip", "device_id", "description"),
    [
        pytest.param("192.168.1.20", "B", DESCRIPTION_GEN2, id="known-device"),
        pytest.param("192.168.1.30", None, DESCRIPTION_GEN2, id="no-musiccast-device"),
        pytest.param(
            "192.168.1.30",
            "C",
            DESCRIPTION_GEN2.replace("AVTransport", "ConnectionManager"),
            id="no-avtransport",
        ),
        pytest.param("192.168.1.30", "C", "<root>", id="malformed-description"),
        pytest.param("192.168.1.30", "C", None, id="no-upnp-description"),
    ],
)
async def test_ssdp_discovery_sets_up_nothing(
    network: MusicCastNetwork, ip: str, device_id: str | None, description: str | None
) -> None:
    """A known device or a renderer that is no usable MusicCast device is not set up."""
    # a known device may announce another description url via SSDP than via mDNS
    location = f"http://{ip}:49154/upnp/desc.xml"
    if device_id is not None:
        network.http.serve_device(ip, device_id, location, description)
    previous_devices = list(network.provider.mc_controller.physical_devices)

    await network.provider.on_upnp_service_discovered(
        SEARCH_TARGET, CaseInsensitiveDict(location=location)
    )

    assert network.provider.mc_controller.physical_devices == previous_devices
    network.mass.players.register.assert_not_called()


@pytest.mark.parametrize(
    ("ip", "device_info", "expected_discovered"),
    [
        pytest.param(
            "192.168.1.30",
            {"device_id": "C"},
            [("C", "192.168.1.30", "http://192.168.1.30:49154/MediaRenderer/desc.xml")],
            id="receiver",
        ),
        pytest.param(
            "2001:db8::30",
            {"device_id": "C"},
            [("C", "2001:db8::30", "http://[2001:db8::30]:49154/MediaRenderer/desc.xml")],
            id="receiver-on-ipv6",
        ),
        pytest.param("192.168.1.30", None, [], id="unreachable"),
        pytest.param("192.168.1.30", {}, [], id="no-device-id"),
    ],
)
async def test_mdns_discovery_checks_the_device(
    network: MusicCastNetwork,
    monkeypatch: pytest.MonkeyPatch,
    ip: str,
    device_info: dict[str, Any] | None,
    expected_discovered: list[tuple[str, str, str]],
) -> None:
    """Only a device with a MusicCast id is set up, with the UPnP description of its address."""
    if device_info is not None:
        network.http.responses[f"http://{format_ip_for_url(ip)}/{MC_DEVICE_INFO_ENDPOINT}"] = (
            device_info
        )
    discovered: list[tuple[str, str, str]] = []

    async def _device_discovered(device_id: str, device_ip: str, description_url: str) -> None:
        discovered.append((device_id, device_ip, description_url))

    monkeypatch.setattr(network.provider, "_device_discovered", _device_discovered)
    address = ip_address(ip)
    address_version = IPVersion.V4Only if address.version == 4 else IPVersion.V6Only
    info = MagicMock()
    info.ip_addresses_by_version.side_effect = lambda version: (
        [address] if version == address_version else []
    )

    await network.provider.on_mdns_service_state_change(
        "receiver._http._tcp.local.", ServiceStateChange.Added, info
    )

    assert discovered == expected_discovered
