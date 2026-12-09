"""Tests for the Home Assistant enrichment of ESPHome-backed Sendspin players."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.player import DeviceInfo

from music_assistant.providers.sendspin.player import SendspinPlayer
from music_assistant.providers.sendspin.provider import SendspinProvider

if TYPE_CHECKING:
    from aiosendspin.server.client import SendspinClient
    from music_assistant_models.config_entries import PlayerConfig

    from music_assistant.mass import MusicAssistant

MAC = "aa:bb:cc:dd:ee:ff"


def _player(*, player_id: str = MAC, hello_mac: str | None = None) -> SendspinPlayer:
    player = SendspinPlayer.__new__(SendspinPlayer)
    player._protocol_id = player_id
    player._player = None
    player.api = cast(
        "SendspinClient",
        SimpleNamespace(
            info_or_none=SimpleNamespace(device_info=SimpleNamespace(mac_address=hello_mac))
        ),
    )
    player._cache = {}
    player._attr_supported_features = set()
    player._attr_device_info = DeviceInfo(manufacturer="ESPHome")
    player._attr_name = "hello name"
    player._config = cast("PlayerConfig", SimpleNamespace(name=None, default_name=None))
    player.logger = Mock()
    return player


def _provider(hass_provider: object | None) -> SendspinProvider:
    provider = SendspinProvider.__new__(SendspinProvider)
    provider.mass = cast(
        "MusicAssistant", SimpleNamespace(get_provider=lambda _domain: hass_provider)
    )
    provider.logger = Mock()
    return provider


def _hass_provider(device_infos: dict[str, dict[str, str | None]]) -> SimpleNamespace:
    return SimpleNamespace(
        available=True,
        get_media_player_device_infos=AsyncMock(return_value=device_infos),
    )


async def test_enrichment_applies_the_name() -> None:
    """An ESPHome player picks up the name Home Assistant has for it."""
    hass = _hass_provider({MAC: {"name": "Kitchen Speaker", "announce_entity_id": None}})
    player = _player()
    await _provider(hass)._apply_hass_esphome_enrichment([player])
    assert player._attr_name == "Kitchen Speaker"
    hass.get_media_player_device_infos.assert_awaited_once_with([MAC], platform="esphome")


async def test_enrichment_matches_an_encrypted_client_by_its_hello_mac() -> None:
    """A key-based client id is no MAC, so the MAC reported in the hello is looked up."""
    hass = _hass_provider({MAC: {"name": "Kitchen Speaker", "announce_entity_id": None}})
    player = _player(player_id="jyu3dS9mC2xHq0yGm7Hn3oUuZz8kPq1wLr5tXv0aB4c", hello_mac=MAC)
    await _provider(hass)._apply_hass_esphome_enrichment([player])
    assert player._attr_name == "Kitchen Speaker"
    hass.get_media_player_device_infos.assert_awaited_once_with([MAC], platform="esphome")


async def test_enrichment_ignores_players_without_a_mac_address() -> None:
    """Players that report no MAC address can not be matched, so they are left alone."""
    hass = _hass_provider({})
    player = _player(player_id="ma_8vpwr9yhy6")
    await _provider(hass)._apply_hass_esphome_enrichment([player])
    hass.get_media_player_device_infos.assert_not_awaited()
    assert player._attr_name == "hello name"


@pytest.mark.parametrize("hass_provider", [None, SimpleNamespace(available=False)])
async def test_enrichment_keeps_the_name_without_hass(hass_provider: object) -> None:
    """A player keeps the name it has while the hass plugin is not available."""
    player = _player()
    await _provider(hass_provider)._apply_hass_esphome_enrichment([player])
    assert player._attr_name == "hello name"


async def test_enrichment_keeps_the_name_of_an_unknown_device() -> None:
    """A device Home Assistant does not know keeps its name."""
    player = _player()
    await _provider(_hass_provider({}))._apply_hass_esphome_enrichment([player])
    assert player._attr_name == "hello name"


async def test_enrichment_keeps_state_on_hass_error() -> None:
    """A transient HA failure keeps the current enrichment instead of dropping it."""
    hass = SimpleNamespace(
        available=True,
        get_media_player_device_infos=AsyncMock(side_effect=RuntimeError("connection lost")),
    )
    player = _player()
    provider = _provider(hass)
    await provider._apply_hass_esphome_enrichment([player])
    assert player._attr_name == "hello name"
    cast("Mock", provider.logger).warning.assert_called_once()
