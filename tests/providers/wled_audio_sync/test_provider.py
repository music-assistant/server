"""Tests for the WLED provider's duplicate-port guard and config-change handling."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ifaddr import IP, Adapter
from music_assistant_models.errors import SetupFailedError

from music_assistant.constants import CONF_PORT, CONF_VALUE_AUTO
from music_assistant.providers.wled_audio_sync.constants import (
    CONF_GAIN_DB,
    CONF_INTERFACE,
    CONF_LATENCY_MS,
    CONF_SCALING_MODE,
    ScalingMode,
)
from music_assistant.providers.wled_audio_sync.provider import WledProvider

PROVIDER_MODULE = "music_assistant.providers.wled_audio_sync.provider"


def _make_adapter(name: str, nice_name: str, *ips: str | tuple[str, int, int]) -> Adapter:
    return Adapter(name, nice_name, [IP(ip, 24, nice_name) for ip in ips])


ADAPTERS = [
    _make_adapter("lo", "lo", "127.0.0.1"),
    _make_adapter("eth0", "eth0", ("fd00::1", 0, 0), "192.168.1.5", "192.168.1.6"),
    _make_adapter("eth1", "Ethernet 2", "10.0.0.5"),
    _make_adapter("ipv6only", "ipv6only", ("fd00::2", 0, 0)),
    _make_adapter("linklocal", "linklocal", "169.254.0.5"),
]


def _make_provider(
    own_port: int = 11988,
    sibling_ports: dict[str, int] | None = None,
    interface: str | None = CONF_VALUE_AUTO,
) -> WledProvider:
    mass = MagicMock()
    config = MagicMock(instance_id="wled_a")
    config.get_value = MagicMock(
        side_effect=lambda key, default=None: interface if key == CONF_INTERFACE else default
    )
    provider = WledProvider(mass, MagicMock(domain="wled_audio_sync"), config, set())
    ports = {"wled_a": own_port, **(sibling_ports or {})}
    mass.config.get_provider_configs = AsyncMock(
        return_value=[MagicMock(instance_id=instance_id) for instance_id in ports]
    )
    mass.config.get_provider_setup_value = MagicMock(
        side_effect=lambda instance_id, _key: ports[instance_id]
    )
    mass.config.get = MagicMock(return_value={CONF_PORT: own_port})
    return provider


async def test_rejects_a_sibling_on_the_same_port() -> None:
    """A second instance on a used port fails with a translated error."""
    provider = _make_provider(11988, {"wled_b": 11988})
    with pytest.raises(SetupFailedError) as exc_info:
        await provider.handle_async_init()
    assert exc_info.value.translation_key == "port_in_use"


async def test_starts_bridge_on_a_free_port() -> None:
    """A unique port starts the bridge."""
    provider = _make_provider(11988, {"wled_b": 11989})
    with patch("music_assistant.providers.wled_audio_sync.provider.WledBridge") as bridge_cls:
        bridge_cls.return_value.start = AsyncMock()
        await provider.handle_async_init()
    bridge_cls.return_value.start.assert_awaited_once()
    assert bridge_cls.call_args.args[2] == 11988


async def test_immediate_apply_keys_update_in_place() -> None:
    """Playback settings change without a reload."""
    provider = _make_provider()
    provider._bridge = MagicMock()
    config = MagicMock()
    values: dict[str, Any] = {CONF_LATENCY_MS: 250, CONF_GAIN_DB: 0, CONF_SCALING_MODE: "linear"}
    config.get_value = MagicMock(side_effect=lambda key, _default=None: values[key])
    await provider.update_config(config, {f"values/{CONF_GAIN_DB}"})
    provider._bridge.update_settings.assert_called_once_with(250, 0.0, ScalingMode.LINEAR)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(CONF_VALUE_AUTO, None), (None, None), ("eth0", "192.168.1.5"), ("eth1", "10.0.0.5")],
)
async def test_interface_is_resolved_to_its_current_address(
    configured: str | None, expected: str | None
) -> None:
    """Only an explicitly selected interface pins the address to send from."""
    provider = _make_provider(interface=configured)
    with (
        patch(f"{PROVIDER_MODULE}.ifaddr.get_adapters", return_value=ADAPTERS),
        patch(f"{PROVIDER_MODULE}.WledBridge") as bridge_cls,
    ):
        bridge_cls.return_value.start = AsyncMock()
        await provider.handle_async_init()
    assert bridge_cls.call_args.kwargs["source_ip"] == expected


@pytest.mark.parametrize("interface", ["gone0", "ipv6only", "linklocal"])
async def test_unavailable_interface_fails_setup(interface: str) -> None:
    """An interface that is gone or holds no usable IPv4 address fails with a translated error."""
    provider = _make_provider(interface=interface)
    with (
        patch(f"{PROVIDER_MODULE}.ifaddr.get_adapters", return_value=ADAPTERS),
        pytest.raises(SetupFailedError) as exc_info,
    ):
        await provider.handle_async_init()
    assert exc_info.value.translation_key == "interface_unavailable"
    assert provider._bridge is None


async def test_interface_options_store_the_name_and_show_the_address() -> None:
    """The automatic choice comes first, followed by the interfaces with a usable address."""
    with patch(f"{PROVIDER_MODULE}.ifaddr.get_adapters", return_value=ADAPTERS):
        entries = await _make_provider().get_config_entries()
    entry = next(entry for entry in entries if entry.key == CONF_INTERFACE)
    assert entry.default_value == CONF_VALUE_AUTO
    assert [(option.value, option.title) for option in entry.options[1:]] == [
        ("eth0", "eth0 (192.168.1.5)"),
        ("eth1", "Ethernet 2 (10.0.0.5)"),
    ]
    assert entry.options[0].value == CONF_VALUE_AUTO


@pytest.mark.parametrize("key", ["other", CONF_INTERFACE])
async def test_other_changes_reload(key: str) -> None:
    """Non-playback changes fall back to a reload."""
    provider = _make_provider()
    provider._bridge = MagicMock()
    with patch("music_assistant.models.plugin.PluginProvider.update_config", AsyncMock()) as sup:
        await provider.update_config(MagicMock(), {f"values/{key}"})
    sup.assert_awaited_once()


async def test_scaling_mode_options_leave_titles_to_translations() -> None:
    """Fixed options carry no title, so their translated names are shown."""
    entries = await _make_provider().get_config_entries()
    scaling = next(entry for entry in entries if entry.key == CONF_SCALING_MODE)
    assert scaling.options
    assert [option.value for option in scaling.options] == [mode.value for mode in ScalingMode]
    assert all(option.title is None for option in scaling.options)
