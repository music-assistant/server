"""Demo Sendspin Clients provider implementation."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, cast

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.helpers.util import format_ip_for_url
from music_assistant.models.player_provider import PlayerProvider

from .constants import (
    ACTION_PRESS_BUTTON,
    ACTION_REFRESH,
    ACTION_RESET,
    ACTION_SEPARATOR,
    CONF_SCENARIOS,
)
from .device import FakeSendspinDevice
from .scenarios import SCENARIOS, SCENARIOS_BY_ID

SENDSPIN_DOMAIN = "sendspin"

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigActionResult, ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.sendspin.provider import SendspinProvider

    from .scenarios import Scenario


class DemoSendspinClientsProvider(PlayerProvider):
    """
    Runs fake Sendspin clients, one per pairing scenario.

    Each device connects to this server's own Sendspin endpoint, so the Sendspin provider
    picks it up as an ordinary client and renders the real approval and pairing
    screens against it. The players themselves belong to the Sendspin provider,
    so this one registers none of its own.
    """

    # the device URLs are built from the streams bind address while loading
    reload_on_streams_network_change = True

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature] | None = None,
    ) -> None:
        """Initialize the provider with no devices running yet."""
        super().__init__(mass, manifest, config, supported_features)
        self._devices: dict[str, FakeSendspinDevice] = {}

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the scenario picker, plus a status and controls per running device."""
        entries: list[ConfigEntry] = [
            ConfigEntry(
                key=CONF_SCENARIOS,
                type=ConfigEntryType.STRING,
                label="Scenarios to run",
                description=(
                    "Each selected scenario connects one fake Sendspin device. "
                    "Reload the provider after changing this."
                ),
                multi_value=True,
                options=[
                    ConfigValueOption(value=scenario.scenario_id, title=scenario.name)
                    for scenario in SCENARIOS
                ],
                default_value=[scenario.scenario_id for scenario in SCENARIOS],
            ),
        ]
        for scenario in self._selected_scenarios():
            entries.extend(self._device_entries(scenario))
        return tuple(entries)

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """Run a device control and re-render the page with the resulting state."""
        scenario_id, _, name = action.partition(ACTION_SEPARATOR)
        if name not in (ACTION_PRESS_BUTTON, ACTION_RESET, ACTION_REFRESH):
            return await super().handle_config_action(action)
        device = self._devices.get(scenario_id)
        if device is not None:
            if name == ACTION_PRESS_BUTTON:
                device.press_pairing_button()
            elif name == ACTION_RESET:
                await self._forget_on_server(device.client_id)
                await device.reset()
        # ACTION_REFRESH needs no side effect: re-rendering is the whole point.
        return await self.get_config_entries()

    async def loaded_in_mass(self) -> None:
        """Start every selected fake device."""
        await super().loaded_in_mass()
        storage_dir = Path(self.mass.storage_path) / self.domain
        await asyncio.to_thread(storage_dir.mkdir, parents=True, exist_ok=True)
        if (server_url := self._server_url()) is None:
            self.logger.error("The Sendspin provider is not loaded, so no fake device can connect")
            return
        for scenario in self._selected_scenarios():
            device = FakeSendspinDevice(scenario, storage_dir, server_url, self.mass.http_session)
            # registered before it starts, so a teardown that begins meanwhile can see it
            self._devices[scenario.scenario_id] = device
            await device.start()
            if self.unloading:
                # ``unload`` already swept whatever it could see, and every device left
                # running would keep reconnecting under an identity the next load reuses
                await self._stop_devices()
                return

    async def unload(self, is_removed: bool = False) -> None:
        """Disconnect every fake device."""
        await self._stop_devices()

    async def _stop_devices(self) -> None:
        """Disconnect and forget every running device, reporting any that would not stop."""
        devices = list(self._devices.values())
        self._devices.clear()
        results = await asyncio.gather(
            *(device.stop() for device in devices), return_exceptions=True
        )
        for device, result in zip(devices, results, strict=True):
            if isinstance(result, BaseException):
                self.logger.error("%s did not shut down cleanly: %s", device.scenario.name, result)

    async def _forget_on_server(self, client_id: str) -> None:
        """Drop this server's own pairing and unpaired-access records for a device."""
        provider = cast("SendspinProvider | None", self.mass.get_provider(SENDSPIN_DOMAIN))
        if provider is None:
            return
        store = provider.server_api.pairing_store
        if await store.record_by_client_id(client_id) is not None:
            try:
                await provider.unpair_client(client_id)
            except ValueError:
                # not connected, so the device cannot be told to forget its own credential
                await store.remove_record(client_id)
        if await store.unpaired_approval(client_id) is not None:
            await provider.set_unpaired_approval(client_id, enabled=False)

    def _selected_scenarios(self) -> list[Scenario]:
        """Return the scenarios the user picked, in their declared order."""
        selected = cast(
            "list[str]",
            self.config.get_value(CONF_SCENARIOS, [s.scenario_id for s in SCENARIOS]),
        )
        return [
            SCENARIOS_BY_ID[scenario_id]
            for scenario_id in selected
            if scenario_id in SCENARIOS_BY_ID
        ]

    def _server_url(self) -> str | None:
        """Return the WebSocket URL of this server's own Sendspin endpoint, if it runs."""
        sendspin = cast("SendspinProvider | None", self.mass.get_provider(SENDSPIN_DOMAIN))
        if sendspin is None:
            return None
        bind_ip = self.mass.streams.bind_ip
        if not bind_ip or bind_ip == "0.0.0.0":  # noqa: S104 - comparison, not a bind
            host = "127.0.0.1"
        elif bind_ip == "::":
            # an IPv6 wildcard bind may not accept IPv4-mapped connections at all
            host = "::1"
        else:
            host = bind_ip
        return f"ws://{format_ip_for_url(host)}:{sendspin.server_port}/sendspin"

    def _device_entries(self, scenario: Scenario) -> list[ConfigEntry]:
        """Return the status label and controls for one fake device."""
        device = self._devices.get(scenario.scenario_id)
        entries: list[ConfigEntry] = [
            ConfigEntry(
                key=f"{scenario.scenario_id}{ACTION_SEPARATOR}divider",
                type=ConfigEntryType.DIVIDER,
                label=scenario.name,
            ),
            ConfigEntry(
                key=f"{scenario.scenario_id}{ACTION_SEPARATOR}status",
                type=ConfigEntryType.LABEL,
                label=_status_text(device),
                description=scenario.description,
            ),
        ]
        if device is None:
            return entries
        if scenario.gesture_gated or device.awaiting_button:
            entries.append(
                ConfigEntry(
                    key=f"{scenario.scenario_id}{ACTION_SEPARATOR}{ACTION_PRESS_BUTTON}",
                    type=ConfigEntryType.ACTION,
                    action=f"{scenario.scenario_id}{ACTION_SEPARATOR}{ACTION_PRESS_BUTTON}",
                    label="Press the pairing button on this device",
                    action_label="Press",
                )
            )
        entries.append(
            ConfigEntry(
                key=f"{scenario.scenario_id}{ACTION_SEPARATOR}{ACTION_REFRESH}",
                type=ConfigEntryType.ACTION,
                action=f"{scenario.scenario_id}{ACTION_SEPARATOR}{ACTION_REFRESH}",
                label="Refresh this device's status",
                action_label="Refresh",
            )
        )
        entries.append(
            ConfigEntry(
                key=f"{scenario.scenario_id}{ACTION_SEPARATOR}{ACTION_RESET}",
                type=ConfigEntryType.ACTION,
                action=f"{scenario.scenario_id}{ACTION_SEPARATOR}{ACTION_RESET}",
                label="Make this device forget the server and reconnect",
                action_label="Reset",
                advanced=True,
            )
        )
        return entries


def _status_text(device: FakeSendspinDevice | None) -> str:
    """Compose the one-line status shown for a device: its secrets and what it waits for."""
    if device is None:
        return "Not running."
    parts = ["Connected." if device.connected else "Not connected."]
    if device.awaiting_button:
        parts.append("Waiting for its pairing button to be pressed.")
    if device.dynamic_pin is not None:
        parts.append(f"PIN on the device right now: {device.dynamic_pin}")
    if device.static_pin is not None:
        parts.append(f"Static PIN: {device.static_pin}")
    if device.pairing_token is not None:
        parts.append(f"Pairing token: {device.pairing_token}")
    if device.last_abort is not None:
        parts.append(f"Last pairing abort: {device.last_abort.value}")
    return " ".join(parts)
