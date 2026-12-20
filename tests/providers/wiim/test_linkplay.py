"""Tests for the generic LinkPlay control protocol of the WiiM provider."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from music_assistant_models.enums import IdentifierType, PlayerFeature, PlayerType, ProtocolRole
from music_assistant_models.errors import PlayerCommandFailed
from pywiim import WiiMError

from music_assistant.providers.wiim.constants import PLAYER_ID_PREFIX
from music_assistant.providers.wiim.grouping import NativeGroupRole
from music_assistant.providers.wiim.helpers import (
    is_official_device,
    is_official_manufacturer,
    linkplay_group_compatible,
    linkplay_slave_uuid_to_player_id,
    linkplay_slave_uuid_to_udn,
)
from music_assistant.providers.wiim.linkplay_player import LinkPlayPlayer
from music_assistant.providers.wiim.provider import WiimProvider

if TYPE_CHECKING:
    from pywiim.models import DeviceInfo as PywiimDeviceInfo

# Verified Edifier MS50A identity used across the tests.
EDIFIER_HTTP_UUID = "FF97F002783E65056579F15F"
EDIFIER_UDN = "uuid:FF97F002-783E-6505-6579-F15FFF97F002"
EDIFIER_PLAYER_ID = f"{PLAYER_ID_PREFIX}{EDIFIER_UDN}"

# A second generic device, used for same-backend grouping tests.
PEER_HTTP_UUID = "AA11BB22CC33DD44EE55FF66"
PEER_UDN = "uuid:AA11BB22-CC33-DD44-EE55-FF66AA11BB22"
PEER_PLAYER_ID = f"{PLAYER_ID_PREFIX}{PEER_UDN}"


class TestIdentityNormalization:
    """The 24-char HTTP UUID must map deterministically to the UPnP UDN/player id."""

    def test_http_uuid_to_udn_matches_hardware(self) -> None:
        """The Edifier HTTP UUID resolves to its verified UPnP UDN."""
        assert linkplay_slave_uuid_to_udn(EDIFIER_HTTP_UUID) == EDIFIER_UDN

    def test_http_uuid_to_player_id(self) -> None:
        """The player id is the prefixed UDN."""
        assert linkplay_slave_uuid_to_player_id(EDIFIER_HTTP_UUID) == EDIFIER_PLAYER_ID

    def test_lowercase_input_normalizes_to_canonical_udn(self) -> None:
        """Case does not matter; the canonical UDN is uppercase."""
        assert linkplay_slave_uuid_to_udn(EDIFIER_HTTP_UUID.lower()) == EDIFIER_UDN

    @pytest.mark.parametrize(
        "value",
        [
            EDIFIER_UDN,
            EDIFIER_UDN.removeprefix("uuid:"),
            EDIFIER_UDN.removeprefix("uuid:").replace("-", ""),
            EDIFIER_UDN.lower(),
        ],
    )
    def test_full_udn_forms_normalize_to_canonical(self, value: str) -> None:
        """Slaves that report a full 32-hex UDN (any form) resolve to the same UDN."""
        assert linkplay_slave_uuid_to_udn(value) == EDIFIER_UDN
        assert linkplay_slave_uuid_to_player_id(value) == EDIFIER_PLAYER_ID

    @pytest.mark.parametrize(
        "value", ["", "tooshort", "ZZ97F002783E65056579F15F", "1" * 30, "1" * 40]
    )
    def test_invalid_uuid_returns_none(self, value: str) -> None:
        """Input that is neither a 24-hex HTTP UUID nor a 32-hex UDN is rejected."""
        assert linkplay_slave_uuid_to_udn(value) is None
        assert linkplay_slave_uuid_to_player_id(value) is None


class TestManufacturerClassification:
    """Only WiiM/Audio Pro manufacturers select the official backend."""

    @pytest.mark.parametrize("manufacturer", ["Linkplay", "linkplay technology", "Audio Pro AB"])
    def test_official_manufacturers(self, manufacturer: str) -> None:
        """Official manufacturers are recognised (mirrors the official SDK)."""
        assert is_official_manufacturer(manufacturer) is True

    @pytest.mark.parametrize("manufacturer", ["Edifier Inc", "", None, "Arylic", "WiiM"])
    def test_generic_manufacturers(self, manufacturer: str | None) -> None:
        """Everything else is treated as generic LinkPlay."""
        assert is_official_manufacturer(manufacturer) is False


class TestOfficialDeviceRouting:
    """A Linkplay manufacturer only selects the official backend for WiiM models."""

    @pytest.mark.parametrize(
        ("manufacturer", "model"),
        [
            ("Linkplay Technology Inc.", "WiiM Pro"),
            ("Linkplay Technology Inc.", "WiiM Amp Ultra"),
            ("Linkplay Technology Inc.", "wiim"),
            ("Linkplay Technology Inc.", "Muzo_Mini"),
            ("Audio Pro AB", "A10 MkII"),
            ("Audio Pro AB", None),
        ],
    )
    def test_official_devices(self, manufacturer: str, model: str | None) -> None:
        """WiiM models and all Audio Pro devices use the official SDK."""
        assert is_official_device(manufacturer, model) is True

    @pytest.mark.parametrize(
        ("manufacturer", "model"),
        [
            ("Linkplay Technology Inc.", "MUZO Cobblestone"),
            ("Linkplay Technology Inc.", None),
            ("Linkplay Technology Inc.", ""),
            ("Edifier Inc", "WiiM Pro"),
            (None, "WiiM Pro"),
        ],
    )
    def test_generic_devices(self, manufacturer: str | None, model: str | None) -> None:
        """Non-WiiM models behind a Linkplay manufacturer stay on the generic backend."""
        assert is_official_device(manufacturer, model) is False


def _slaves(uuids: list[str]) -> list[dict[str, str]]:
    """Build a pywiim get_slaves_info()-style slave list."""
    return [{"uuid": uuid, "ip": f"10.0.0.{index + 2}"} for index, uuid in enumerate(uuids)]


def _device_info(wmrm_version: str = "4.2", *, legacy: bool = False) -> PywiimDeviceInfo:
    """Build a device-info stand-in; legacy=True marks it as a Wi-Fi-Direct device."""
    return cast(
        "PywiimDeviceInfo",
        SimpleNamespace(wmrm_version=wmrm_version, needs_wifi_direct_multiroom=legacy),
    )


@pytest.fixture
def mock_provider() -> MagicMock:
    """Create a mock WiimProvider suitable for constructing players."""
    provider = MagicMock()
    provider.instance_id = "wiim_test"
    provider.domain = "wiim"
    provider.protocols = []
    provider.native_groups = _mock_native_groups()
    provider.mass = MagicMock()
    provider.mass.players = MagicMock()
    config = MagicMock()
    config.name = None
    config.default_name = "Edifier MS50A"
    config.enabled = True
    config.player_type = None
    config.get_value = MagicMock(return_value=None)
    provider.mass.config.get_base_protocol_config.return_value = config
    # used by the core final-state calculation to resolve power/volume controls
    provider.mass.config.get_player_value = MagicMock(
        side_effect=lambda _player_id, _key, default=None: default
    )
    return provider


def _mock_native_groups() -> MagicMock:
    """Create a coordinator mock that reports a standalone topology by default."""
    groups = MagicMock()
    groups.role_of.return_value = NativeGroupRole.STANDALONE
    groups.members_of.return_value = []
    groups.channel_layout_of.return_value = None
    groups.can_group_with.return_value = set()
    groups.refresh_leader = AsyncMock()
    groups.reconcile = AsyncMock()
    groups.set_members = AsyncMock()
    groups.schedule_reconcile = MagicMock()
    groups.schedule_republish = MagicMock()
    groups.unregister = MagicMock()
    groups.is_unknown_leader_follower = MagicMock(return_value=False)
    groups.set_self_role = MagicMock(return_value=False)
    return groups


@pytest.fixture
def mock_client() -> MagicMock:
    """Create a mock low-level WiiMClient with the group and volume methods the shell uses."""
    client = MagicMock()
    client.host = "192.168.1.50"
    client.get_device_info_model = AsyncMock(
        return_value=SimpleNamespace(
            uuid=EDIFIER_HTTP_UUID, wmrm_version="4.2", firmware="Linkplay.4.6.430230"
        )
    )
    client.get_slaves_info = AsyncMock(return_value=_slaves([]))
    client.get_device_group_info = AsyncMock(return_value=SimpleNamespace(role="solo"))
    client.capabilities = {}
    client.join_slave = AsyncMock()
    client.leave_group = AsyncMock()
    client.get_player_status = AsyncMock(return_value={"volume": 20, "mute": False})
    client.send_command = AsyncMock(return_value={})
    client.set_mute = AsyncMock()
    return client


@pytest.fixture
def mock_upnp_device() -> MagicMock:
    """Create a mock async-upnp-client UpnpDevice."""
    device = MagicMock()
    device.manufacturer = "Edifier Inc"
    device.model_name = "Edifier MS50A"
    device.friendly_name = "Edifier MS50A"
    device.udn = EDIFIER_UDN
    return device


def _make_shell(
    provider: MagicMock,
    client: MagicMock,
    upnp_device: MagicMock,
    player_id: str = EDIFIER_PLAYER_ID,
) -> LinkPlayPlayer:
    player = LinkPlayPlayer(
        provider=provider,
        protocol_id=player_id,
        client=client,
        upnp_device=upnp_device,
        description_url="http://192.168.1.50:49152/description.xml",
        mac_address="AA:BB:CC:DD:EE:FF",
    )
    player.update_state = MagicMock()  # type: ignore[misc,method-assign]
    # a modern, router-based device so compatibility checks pass by default
    player._cached_device_info = _device_info("4.2")
    return player


class TestShellConstruction:
    """The protocol exposes device identity, the volume and mute of the device and grouping."""

    def test_is_a_control_protocol(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """The protocol controls a player of its own, whose audio comes from other protocols."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        assert player.role == ProtocolRole.CONTROL
        assert player.type == PlayerType.PLAYER

    def test_reports_the_reachability_of_the_linkplay_api(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """The availability it reports is that of the LinkPlay HTTP API, not of an output."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        assert player.available is True
        player._linkplay_available = False
        assert player.available is False

    def test_prefers_dlna_default_output(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """The shell steers automatic output selection at its linked DLNA protocol."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        assert player.default_output_protocol_domain == "dlna"

    def test_device_info_identifiers(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """UUID/IP/MAC identifiers are set so DLNA/AirPlay children link by identity."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        identifiers = player.device_info.identifiers
        assert identifiers[IdentifierType.UUID] == EDIFIER_UDN.removeprefix("uuid:")
        assert identifiers[IdentifierType.IP_ADDRESS] == "192.168.1.50"
        assert identifiers[IdentifierType.MAC_ADDRESS] == "AA:BB:CC:DD:EE:FF"

    def test_has_no_native_playback(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """The shell must not implement native playback: no play_media, no PLAY_MEDIA."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        # play_media is only defined on the base Player as the default reject stub, never
        # overridden here, so the shell exposes no native PLAY_MEDIA feature.
        assert "play_media" not in LinkPlayPlayer.__dict__
        assert PlayerFeature.PLAY_MEDIA not in player._attr_supported_features
        # no eventing/state-machine internals leaked from the old backend
        for leaked in ("_push_state", "_connect_eventing", "_refresh_state", "_dmr_device"):
            assert not hasattr(player, leaked)


class TestHealthGating:
    """Native grouping is only offered while the LinkPlay HTTP API is reachable."""

    def test_set_members_feature_requires_health(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """SET_MEMBERS is withdrawn when the LinkPlay API is unreachable."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        assert PlayerFeature.SET_MEMBERS in player.supported_features
        player._linkplay_available = False
        assert PlayerFeature.SET_MEMBERS not in player.supported_features

    def test_prefers_native_grouping_when_healthy(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A reachable shell prefers native LinkPlay grouping over a linked protocol."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        assert player.prefer_native_grouping is True
        player._linkplay_available = False
        assert player.prefer_native_grouping is False

    def test_can_group_with_delegates_to_coordinator(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """can_group_with returns exactly the coordinator's candidate set for this player."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        mock_provider.native_groups.can_group_with.return_value = {PEER_PLAYER_ID}
        assert player.can_group_with == {PEER_PLAYER_ID}
        mock_provider.native_groups.can_group_with.assert_called_once_with(player)

    def test_native_available_reflects_health(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """native_available (used by the coordinator) tracks the LinkPlay API reachability."""
        healthy = _make_shell(mock_provider, mock_client, mock_upnp_device)
        healthy._linkplay_available = True
        assert healthy.native_available is True
        unhealthy = _make_shell(mock_provider, mock_client, mock_upnp_device)
        unhealthy._linkplay_available = False
        assert unhealthy.native_available is False

    def test_native_group_compat_follows_can_group_with(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A peer is native-compatible exactly when the coordinator offers it as a candidate."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        peer = MagicMock(protocol_id=PEER_PLAYER_ID)
        mock_provider.native_groups.can_group_with.return_value = {PEER_PLAYER_ID}
        assert player.is_native_group_compatible(peer) is True
        other = MagicMock(protocol_id="wiim_uuid:not-a-candidate")
        assert player.is_native_group_compatible(other) is False


class TestGrouping:
    """Grouping is delegated to the shared native coordinator across both backends."""

    async def test_set_members_delegates_to_coordinator(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """set_members forwards the add/remove batch to the coordinator unchanged."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        await player.set_members(
            player_ids_to_add=[PEER_PLAYER_ID], player_ids_to_remove=["wiim_uuid:gone"]
        )
        mock_provider.native_groups.set_members.assert_awaited_once_with(
            player, [PEER_PLAYER_ID], ["wiim_uuid:gone"]
        )

    def test_api_unreachable_gates_only_native_grouping(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """An unreachable LinkPlay API withdraws only native grouping, not the broad lock."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = False
        # the broad lock stays off, so core may still group this device via a linked protocol
        assert player.grouping_locked is False
        # but native grouping is gated: the raw SET_MEMBERS is withdrawn ...
        assert PlayerFeature.SET_MEMBERS not in player.supported_features
        # ... and the coordinator offers no native peers for an unreachable device
        assert player.can_group_with == set()

    def test_unknown_leader_follower_locks_grouping(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A reachable shell that follows an undiscovered group withdraws ALL grouping."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        mock_provider.native_groups.is_unknown_leader_follower.return_value = True
        # the broad lock holds, so even a linked-protocol group is withdrawn in the final state
        assert player.grouping_locked is True

    def test_api_outage_locks_a_native_group_member(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A device already in a native group whose API drops is broadly locked (can't leave it)."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = False
        mock_provider.native_groups.role_of.return_value = NativeGroupRole.LEADER
        # a protocol regroup would leave it in both groups, since the native ungroup can't run
        assert player.grouping_locked is True

    def test_healthy_native_group_member_not_broadly_locked(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A reachable native group member can still be regrouped (core natively ungroups first)."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        mock_provider.native_groups.role_of.return_value = NativeGroupRole.FOLLOWER
        assert player.grouping_locked is False

    def test_grouping_rebuild_lock_serializes_with_address_change(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """The lock the coordinator holds during a command is the shell's address-rebuild lock."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        assert player.grouping_rebuild_lock is player._rebuild_lock


class TestTopology:
    """The coordinator publishes resolved membership onto the shell."""

    def test_on_native_group_update_publishes_leader_members(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A leader publishes exactly the members the coordinator resolved for it."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        mock_provider.native_groups.members_of.return_value = [EDIFIER_PLAYER_ID, PEER_PLAYER_ID]
        player.on_native_group_update()
        assert player._attr_group_members == [EDIFIER_PLAYER_ID, PEER_PLAYER_ID]

    def test_on_native_group_update_clears_members_for_follower(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A standalone/follower shell publishes no members of its own."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._attr_group_members = ["stale"]
        mock_provider.native_groups.members_of.return_value = []
        player.on_native_group_update()
        assert player._attr_group_members == []

    async def test_poll_pushes_topology_to_coordinator(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A poll refreshes reachability and forces a coordinator topology read."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        await player.poll()
        mock_client.get_device_info_model.assert_awaited()
        mock_provider.native_groups.refresh_leader.assert_awaited_with(player, force=True)


class TestVolume:
    """The level and mute of the device go through its LinkPlay HTTP API."""

    async def test_poll_shows_the_level_and_mute_of_the_device(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A poll shows the level and mute the device reports."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        mock_client.get_player_status.return_value = {"volume": 26, "mute": False}

        await player.poll()

        assert (player.volume_level, player.volume_muted) == (26, False)

    async def test_poll_shows_a_level_reported_as_text_as_a_number(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A legacy LinkPlay device, such as an Arylic, whose level comes as text shows a number."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        mock_client.get_player_status.return_value = {"volume": "26", "mute": False}

        await player.poll()

        assert player.volume_level == 26

    async def test_poll_reads_no_volume_while_the_api_is_unreachable(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A device whose LinkPlay API does not answer is not asked for its volume."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        mock_client.get_device_info_model = AsyncMock(side_effect=WiiMError("down"))

        await player.poll()

        mock_client.get_player_status.assert_not_awaited()

    async def test_refresh_volume_reads_the_level_and_mute_of_the_device(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A fresh read shows a level set on the device itself since the last poll."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        player._attr_volume_level = 75
        mock_client.get_player_status.return_value = {"volume": 1, "mute": False}

        await player.refresh_volume()

        assert (player.volume_level, player.volume_muted) == (1, False)
        # only the volume is read, not the reachability or the group topology of a poll
        mock_client.get_device_info_model.assert_not_awaited()
        mock_provider.native_groups.refresh_leader.assert_not_awaited()

    async def test_a_volume_command_given_during_a_read_lands_after_it(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """
        A volume command given while a read is under way waits for it, so it keeps its level.

        The device answered the read with its level from before the command, which would
        otherwise replace the level the command set.
        """
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        player._attr_volume_level = 75
        player._attr_volume_muted = False
        read_started = asyncio.Event()
        answer = asyncio.Event()

        async def slow_read() -> dict[str, object]:
            read_started.set()
            await answer.wait()
            return {"volume": 75, "mute": False}

        mock_client.get_player_status.side_effect = slow_read
        refresh = asyncio.create_task(player.refresh_volume())
        await read_started.wait()
        command = asyncio.create_task(player.volume_set(1))
        await asyncio.sleep(0)
        # the command waits for the read
        mock_client.send_command.assert_not_awaited()
        answer.set()
        await asyncio.gather(refresh, command)

        assert player.volume_level == 1
        mock_client.send_command.assert_awaited_once_with("setPlayerCmd:vol:1")

    async def test_a_read_started_during_a_volume_command_waits_for_it(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A read started while a volume command is under way asks the device after it."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        player._attr_volume_level = 75
        player._attr_volume_muted = False
        command_sent = asyncio.Event()
        device_done = asyncio.Event()

        async def slow_command(_command: str) -> dict[str, object]:
            command_sent.set()
            await device_done.wait()
            return {}

        mock_client.send_command.side_effect = slow_command
        mock_client.get_player_status.return_value = {"volume": 1, "mute": False}
        command = asyncio.create_task(player.volume_set(1))
        await command_sent.wait()
        refresh = asyncio.create_task(player.refresh_volume())
        await asyncio.sleep(0)
        # the read waits for the command
        mock_client.get_player_status.assert_not_awaited()
        device_done.set()
        await asyncio.gather(command, refresh)

        mock_client.get_player_status.assert_awaited_once()
        assert player.volume_level == 1

    async def test_refresh_volume_reads_nothing_while_the_api_is_unreachable(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A device whose LinkPlay API does not answer keeps the level it holds."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = False
        player._attr_volume_level = 26

        await player.refresh_volume()

        mock_client.get_player_status.assert_not_awaited()
        assert player.volume_level == 26

    async def test_volume_set_sends_the_exact_level(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """
        A level goes to the device as it is given.

        29 is a level pywiim's set_volume would send as 28.
        """
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._attr_volume_muted = False

        await player.volume_set(29)

        mock_client.send_command.assert_awaited_once_with("setPlayerCmd:vol:29")
        assert player.volume_level == 29

    async def test_a_level_set_while_muted_is_sent_before_the_unmute(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """
        A level set while muted shows, and only reaches the device with the unmute.

        The firmware lifts the mute on any volume command, so the level is held until the
        unmute and sent before it, so the speaker never plays at the level it was muted at.
        """
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        await player.volume_mute(True)

        await player.volume_set(29)
        # a poll while the device is still muted at its own level keeps the level set
        mock_client.get_player_status.return_value = {"volume": 26, "mute": True}
        await player.poll()

        mock_client.send_command.assert_not_awaited()
        assert (player.volume_level, player.volume_muted) == (29, True)

        device = MagicMock()
        device.attach_mock(mock_client.send_command, "send_command")
        device.attach_mock(mock_client.set_mute, "set_mute")
        await player.volume_mute(False)

        assert device.mock_calls == [call.send_command("setPlayerCmd:vol:29"), call.set_mute(False)]
        assert (player.volume_level, player.volume_muted) == (29, False)
        assert player._volume_while_muted is None

    async def test_a_device_unmuted_on_its_own_drops_the_held_level(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A device unmuted on the device itself plays at the level it reports."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        await player.volume_mute(True)
        await player.volume_set(29)
        mock_client.get_player_status.return_value = {"volume": 26, "mute": False}

        await player.poll()

        assert (player.volume_level, player.volume_muted) == (26, False)
        # the level set while muted is gone, so an unmute sends no level
        await player.volume_mute(False)
        mock_client.send_command.assert_not_awaited()
        mock_client.set_mute.assert_awaited_with(False)

    async def test_a_command_the_device_does_not_take_fails(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A failed volume or mute command fails as a player command and changes nothing."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._attr_volume_level = 26
        player._attr_volume_muted = False
        mock_client.send_command.side_effect = WiiMError("down")
        mock_client.set_mute.side_effect = WiiMError("down")

        with pytest.raises(PlayerCommandFailed):
            await player.volume_set(29)
        with pytest.raises(PlayerCommandFailed):
            await player.volume_mute(True)

        assert (player.volume_level, player.volume_muted) == (26, False)


class TestGroupCompatibility:
    """Only compatible, modern router-based generic LinkPlay devices may be grouped."""

    def test_same_major_generation_compatible(self) -> None:
        """4.2 and 4.3 (same WMRM major, router-based) can be grouped."""
        first = _device_info("4.2")
        second = _device_info("4.3")
        assert linkplay_group_compatible(first, second) is True

    def test_wifi_direct_rejected(self) -> None:
        """A legacy Wi-Fi-Direct device is never grouped."""
        first = _device_info("4.2")
        second = _device_info("2.0", legacy=True)
        assert linkplay_group_compatible(first, second) is False

    def test_different_major_generation_rejected(self) -> None:
        """Different WMRM major generations are not grouped."""
        first = _device_info("4.2")
        second = _device_info("3.0")
        assert linkplay_group_compatible(first, second) is False

    def test_unknown_device_info_rejected(self) -> None:
        """An unknown (missing) device info is treated as incompatible."""
        known = _device_info("4.2")
        assert linkplay_group_compatible(None, known) is False

    def test_unknown_generation_rejected(self) -> None:
        """A device whose WMRM generation cannot be determined is not grouped."""
        known = _device_info("4.2")
        unknown = cast(
            "PywiimDeviceInfo",
            SimpleNamespace(wmrm_version=None, needs_wifi_direct_multiroom=False),
        )
        assert linkplay_group_compatible(known, unknown) is False


class TestRefreshResilience:
    """A poll refreshes reachability and pushes topology without blocking on a blip."""

    async def test_reachable_refresh_marks_healthy(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A successful device-info read keeps the shell reachable and caches the info."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = False
        await player.poll()
        assert player._linkplay_available is True
        assert player._cached_device_info is not None

    async def test_unreachable_api_marks_unhealthy(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A failed device-info read marks the shell unhealthy, withdrawing NATIVE grouping."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        mock_client.get_device_info_model = AsyncMock(side_effect=WiiMError("down"))
        await player.poll()
        assert player._linkplay_available is False
        # only native grouping is gated; the broad lock stays off so a linked protocol can group
        assert PlayerFeature.SET_MEMBERS not in player.supported_features
        assert player.grouping_locked is False

    async def test_setup_without_primed_info_does_full_refresh(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A shell built without a primed device info probes the API during setup."""
        player = LinkPlayPlayer(
            provider=mock_provider,
            protocol_id=EDIFIER_PLAYER_ID,
            client=mock_client,
            upnp_device=mock_upnp_device,
            description_url="http://192.168.1.50:49152/description.xml",
        )
        player.update_state = MagicMock()  # type: ignore[misc,method-assign]
        mock_provider.protocols = [player]
        assert player._linkplay_available is False
        await player.setup()
        mock_client.get_device_info_model.assert_awaited_once()
        assert player._linkplay_available is True


class TestAddressChange:
    """A moved device rebuilds its low-level client without touching the MA player."""

    async def test_successful_rebuild_swaps_client(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A reachable new address swaps in a fresh client and updates the IP identifier."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        new_client = MagicMock(host="192.168.1.99")
        new_client.get_device_info_model = AsyncMock(return_value=SimpleNamespace(uuid=""))
        new_client.get_slaves_info = AsyncMock(return_value=_slaves([]))
        mock_provider.protocols = [player]
        with patch(
            "music_assistant.providers.wiim.linkplay_player.WiiMClient", return_value=new_client
        ):
            await player.async_handle_address_change(
                "192.168.1.99", mock_upnp_device, "http://192.168.1.99:49152/description.xml"
            )
        assert player._client is new_client
        assert player.device_info.identifiers[IdentifierType.IP_ADDRESS] == "192.168.1.99"

    async def test_failed_rebuild_keeps_old_client(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """If the new address is unreachable, the existing client is preserved."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        new_client = MagicMock(host="192.168.1.99")
        new_client.get_device_info_model = AsyncMock(side_effect=WiiMError("unreachable"))
        with patch(
            "music_assistant.providers.wiim.linkplay_player.WiiMClient", return_value=new_client
        ):
            await player.async_handle_address_change(
                "192.168.1.99", mock_upnp_device, "http://192.168.1.99:49152/description.xml"
            )
        assert player._client is mock_client


class TestProviderRouting:
    """Discovery classifies a device and routes it to the correct backend."""

    async def test_generic_device_attaches_its_control_protocol(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A reachable generic LinkPlay device is attached as a LinkPlay control protocol."""
        mock_provider.protocols = []
        registered: list[Any] = []
        mock_provider.mass.players.register = AsyncMock(side_effect=registered.append)
        with patch("music_assistant.providers.wiim.provider.WiiMClient", return_value=mock_client):
            await WiimProvider.try_add_linkplay_player(
                mock_provider,
                EDIFIER_PLAYER_ID,
                "192.168.1.50",
                mock_upnp_device,
                "http://192.168.1.50:49152/description.xml",
                "AA:BB:CC:DD:EE:FF",
            )
        assert registered
        assert isinstance(registered[0], LinkPlayPlayer)
        # discovery does a single authoritative device-info probe that primes the protocol:
        # setup must not repeat it, and the protocol is attached already reachable.
        mock_client.get_device_info_model.assert_awaited_once()
        assert registered[0]._linkplay_available is True
        # the live topology is read only after the protocol is attached (a read taken during
        # setup, before the attach, would be discarded by the coordinator).
        mock_provider.native_groups.refresh_leader.assert_awaited_with(registered[0], force=True)

    async def test_unreachable_device_not_attached(
        self, mock_provider: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A device that does not answer the LinkPlay API is not attached."""
        mock_provider.mass.players.register = AsyncMock()
        bad_client = MagicMock()
        bad_client.get_device_info_model = AsyncMock(side_effect=WiiMError("no api"))
        with patch("music_assistant.providers.wiim.provider.WiiMClient", return_value=bad_client):
            await WiimProvider.try_add_linkplay_player(
                mock_provider,
                EDIFIER_PLAYER_ID,
                "192.168.1.50",
                mock_upnp_device,
                "http://192.168.1.50:49152/description.xml",
            )
        mock_provider.mass.players.register.assert_not_called()

    async def test_device_of_a_disabled_player_is_not_contacted(
        self, mock_provider: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """Discovery leaves a LinkPlay device alone while the server does not want it."""
        mock_provider.mass.players.wants_protocol = MagicMock(return_value=False)
        mock_provider.mass.players.register = AsyncMock()
        with patch("music_assistant.providers.wiim.provider.WiiMClient") as client_class:
            await WiimProvider.try_add_linkplay_player(
                mock_provider,
                EDIFIER_PLAYER_ID,
                "192.168.1.50",
                mock_upnp_device,
                "http://192.168.1.50:49152/description.xml",
            )
        client_class.assert_not_called()
        mock_provider.mass.players.register.assert_not_called()
        mock_provider.mass.players.wants_protocol.assert_called_once_with(EDIFIER_PLAYER_ID)

    @pytest.mark.parametrize("wanted", [True, False], ids=["skipped", "disabled"])
    async def test_official_device_the_attach_does_not_take_gets_no_connection(
        self, mock_provider: MagicMock, wanted: bool
    ) -> None:
        """
        An official device sets up its SDK connection only once it is attached.

        :param wanted: Whether the server wants the protocol; when it does, the attach
            skips it (its player got disabled meanwhile).
        """
        mock_provider.mass.players.wants_protocol = MagicMock(return_value=wanted)
        mock_provider.mass.players.register = AsyncMock()
        # nothing is attached under the id: the controller kept the object for itself
        mock_provider.get_protocol = MagicMock(return_value=None)
        with patch(
            "music_assistant.providers.wiim.player.async_create_wiim_device", AsyncMock()
        ) as create_device:
            await WiimProvider.try_add_player(
                mock_provider,
                "wiim_uuid:official",
                "192.168.1.60",
                MagicMock(udn="uuid:official", friendly_name="WiiM Pro"),
                "http://192.168.1.60:49152/description.xml",
            )
        assert mock_provider.mass.players.register.await_count == (1 if wanted else 0)
        create_device.assert_not_awaited()
        mock_provider.native_groups.refresh_leader.assert_not_awaited()

    async def test_discovery_offers_the_manually_added_addresses(
        self, mock_provider: MagicMock
    ) -> None:
        """discover_players() probes every manually configured address."""
        mock_provider.config.get_value = MagicMock(return_value=[" 192.168.1.70 ", "192.168.1.71"])
        mock_provider._discover_device = AsyncMock()
        mock_provider._candidate_locations = MagicMock(side_effect=lambda ip: (ip,))

        await WiimProvider.discover_players(mock_provider)

        assert [call.args[0] for call in mock_provider._discover_device.await_args_list] == [
            "192.168.1.70",
            "192.168.1.71",
        ]


class TestFinalGroupingState:
    """The FINAL state gates native grouping by API health but keeps linked-protocol grouping."""

    def test_healthy_native_keeps_set_members(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A reachable, standalone shell keeps native SET_MEMBERS and no broad lock."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        assert PlayerFeature.SET_MEMBERS in player.supported_features
        assert player.grouping_locked is False


class TestAvailabilityRepublish:
    """A native-availability flip re-publishes peers so their candidate sets don't go stale."""

    async def test_health_flip_republishes_peers(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """Losing the LinkPlay API re-publishes every native peer."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True
        mock_client.get_device_info_model = AsyncMock(side_effect=WiiMError("down"))

        await player._refresh_reachability()

        mock_provider.native_groups.schedule_republish.assert_called()

    async def test_no_republish_when_health_unchanged(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """A refresh that does not change availability does not churn peers."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = True

        await player._refresh_reachability()  # stays reachable

        mock_provider.native_groups.schedule_republish.assert_not_called()

    async def test_address_change_recovery_republishes_peers(
        self, mock_provider: MagicMock, mock_client: MagicMock, mock_upnp_device: MagicMock
    ) -> None:
        """Recovering an unavailable shell via an address change re-publishes its peers."""
        player = _make_shell(mock_provider, mock_client, mock_upnp_device)
        player._linkplay_available = False
        new_client = MagicMock(host="192.168.1.99")
        new_client.get_device_info_model = AsyncMock(return_value=SimpleNamespace(uuid=""))
        new_client.get_slaves_info = AsyncMock(return_value=_slaves([]))
        with patch(
            "music_assistant.providers.wiim.linkplay_player.WiiMClient", return_value=new_client
        ):
            await player.async_handle_address_change(
                "192.168.1.99", mock_upnp_device, "http://192.168.1.99:49152/description.xml"
            )

        mock_provider.native_groups.schedule_republish.assert_called()
