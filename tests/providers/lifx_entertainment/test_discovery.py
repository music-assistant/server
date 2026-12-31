"""Tests for searching LIFX lights on the networks of the user's devices."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from lifx_entertainment import LifxDevice

from music_assistant.providers.lifx_entertainment import discovery
from music_assistant.providers.lifx_entertainment.discovery import discover_lights

if TYPE_CHECKING:
    import pytest


class _Network:
    """Records from which address each search is sent, and to which addresses."""

    def __init__(self, lights: dict[str | None, list[LifxDevice]], broken: str | None) -> None:
        """
        Set up the lights that answer.

        :param lights: The lights that answer a search, by the address it is sent from.
        :param broken: An address of this host that can not be used any more.
        """
        self.lights = lights
        self.broken = broken
        self.searches: list[tuple[str | None, list[str]]] = []
        self.transports: list[MagicMock] = []

    def make_transport(self) -> MagicMock:
        """Return a stand-in for a socket."""
        transport = MagicMock(source_ip=None)

        async def _open(local_addr: tuple[str, int]) -> None:
            if local_addr[0] == self.broken:
                raise OSError("Cannot assign requested address")
            transport.source_ip = local_addr[0]

        transport.open = _open
        self.transports.append(transport)
        return transport

    async def discover(
        self,
        transport: Any = None,
        *,
        timeout: float,
        broadcast: str = "broadcast",
        hosts: list[str] | None = None,
    ) -> list[LifxDevice]:
        """Answer a search of the library."""
        assert timeout > 0
        source_ip = transport.source_ip if transport else None
        self.searches.append((source_ip, [broadcast, *(hosts or [])]))
        return self.lights.get(source_ip, [])


def _light(serial: str, label: str, host: str) -> LifxDevice:
    return LifxDevice(serial, host, port=56700, label=label)


async def _discover(
    monkeypatch: pytest.MonkeyPatch, network: _Network, source_ips: list[str], hosts: list[str]
) -> list[LifxDevice]:
    """Search for lights on a host with the given addresses."""
    monkeypatch.setattr(discovery, "LifxTransport", network.make_transport)
    monkeypatch.setattr(discovery, "discover_devices", network.discover)
    mass = MagicMock()
    mass.streams.get_source_ips = AsyncMock(return_value=source_ips)
    return await discover_lights(mass, hosts)


async def test_every_network_is_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    """A light on the second network is found, and one that is on both is listed once."""
    desk = _light("d073d5000001", "Desk", "192.168.1.20")
    attic = _light("d073d5000002", "Attic", "192.168.20.20")
    network = _Network({"192.168.1.10": [desk], "192.168.20.5": [desk, attic]}, broken=None)

    found = await _discover(monkeypatch, network, ["192.168.1.10", "192.168.20.5"], [])

    assert found == [attic, desk]
    assert network.searches == [("192.168.1.10", ["broadcast"]), ("192.168.20.5", ["broadcast"])]
    assert all(transport.close.called for transport in network.transports)


async def test_a_light_is_asked_directly_from_any_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """The address of a light can be outside the searched network, so the OS picks the way."""
    attic = _light("d073d5000002", "Attic", "10.0.0.20")
    network = _Network({None: [attic]}, broken=None)

    found = await _discover(monkeypatch, network, ["192.168.1.10"], ["10.0.0.20", "10.0.0.21"])

    assert found == [attic]
    assert network.searches == [
        ("192.168.1.10", ["broadcast"]),
        (None, ["10.0.0.20", "10.0.0.21"]),
    ]


async def test_the_os_picks_the_network_without_an_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host without an address to search from still searches."""
    network = _Network({}, broken=None)

    assert await _discover(monkeypatch, network, [], []) == []

    assert network.searches == [("0.0.0.0", ["broadcast"])]


async def test_a_lost_network_does_not_stop_the_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lights of the other networks are found when an address is gone."""
    desk = _light("d073d5000001", "Desk", "192.168.1.20")
    network = _Network({"192.168.1.10": [desk]}, broken="192.168.20.5")

    assert await _discover(monkeypatch, network, ["192.168.20.5", "192.168.1.10"], []) == [desk]
