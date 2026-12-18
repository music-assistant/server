"""Tests for control-capable players in the AirPlay provider."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import (
    ImageType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.errors import MediaNotFoundError, PlayerCommandFailed
from music_assistant_models.media_items import MediaItemImage
from pyatv import exceptions as pyatv_exceptions
from pyatv.auth.hap_pairing import AuthenticationType, parse_credentials
from pyatv.const import (
    DeviceState,
    FeatureName,
    PairingRequirement,
    PowerState,
    Protocol,
)
from pyatv.const import MediaType as PyatvMediaType
from pyatv.core import CoreStateDispatcher
from pyatv.core.facade import FacadeAudio
from pyatv.interface import App, AppleTV, ArtworkInfo, Playing
from pyatv.protocols.mrp import MrpAudio, MrpMetadata, messages, protobuf
from pyatv.protocols.mrp.protobuf.ContentItemMetadata_pb2 import ContentItemMetadata
from pyatv.protocols.mrp.protobuf.ProtocolMessage_pb2 import ProtocolMessage
from pyatv.settings import MrpTunnel
from zeroconf import ServiceStateChange

from music_assistant.models.player import PlayerMedia
from music_assistant.providers.airplay.constants import (
    AIRPLAY_DISCOVERY_TYPE,
    COMPANION_DISCOVERY_TYPE,
    CONF_AIRPLAY_CREDENTIALS,
    CONF_COMPANION_CREDENTIALS,
    CONF_HOMEPODS_ONLY,
    CONF_IGNORE_VOLUME,
    CONF_MRP_CREDENTIALS,
    CONF_NATIVE_MRP_CREDENTIALS,
    CONF_STORED_VOLUME,
    EXTERNAL_ARTWORK_PATH_PREFIX,
    MRP_DISCOVERY_TYPE,
)
from music_assistant.providers.airplay.control_player import AirPlayControlPlayer
from music_assistant.providers.airplay.player import AirPlayPlayer, GenericAirPlayPlayer
from music_assistant.providers.airplay.provider import AirPlayProvider
from music_assistant.providers.airplay.speaker import AirPlaySpeaker
from music_assistant.providers.airplay.stream import AirPlayStream

PLAYER_ID = "apaabbccddeeff"
DEVICE_ID = "AA:BB:CC:DD:EE:FF"
DACP_ID = "0123456789ABCDEF"
AP2_FEATURES = "0x4A7FDFD5,0x3C177FDE"
HOMEVIEW_PI = "2e388006-13ba-4041-9a67-25dd4a43d536"
HOMEVIEW_PSI = "8F6E2C1A-4B3D-4E5F-9A7B-1C2D3E4F5A6B"
# controller key (seed, public key) and accessory key, as cliairplay's pair-setup stores them
STREAMING_CREDENTIALS = "11" * 32 + "22" * 32 + "33" * 32


def _service_info(
    service_type: str,
    *,
    properties: dict[str, str] | None = None,
    address: str = "192.168.1.10",
) -> MagicMock:
    """Create an mDNS service-info mock."""
    info = MagicMock()
    info.type = service_type
    info.name = f"test.{service_type}"
    info.port = 7000 if service_type == AIRPLAY_DISCOVERY_TYPE else 49152
    info.decoded_properties = properties or {}
    info.properties = {
        key.encode(): value.encode() for key, value in info.decoded_properties.items()
    }
    info.addresses = [b"\xc0\xa8\x01\x0a"]
    info.parsed_addresses.return_value = [address]
    return info


def _make_control_player(
    *,
    model: str = "Apple TV 4K",
    companion_flags: str | None = "0x367A2",
    config_values: dict[str, object] | None = None,
    setup_data: dict[str, object] | None = None,
) -> AirPlayControlPlayer:
    """Create a control-capable AirPlay player with mocked provider state."""
    provider = MagicMock()
    provider.instance_id = "airplay"
    provider.dacp_id = DACP_ID
    provider.logger = logging.getLogger("test.airplay.apple")
    config = MagicMock()
    values = config_values or {}
    config.get_value.side_effect = lambda key, default=None: values.get(key, default)
    config.update.side_effect = values.update
    provider.mass.config.get_base_protocol_config.return_value = config
    provider.mass.config.save_player_config = AsyncMock()
    # Credentials live in the protocol's (encrypted) setup_data; serve them through the
    # protocol config and the mass.config setter that _update_setup_data uses.
    # The same dict object is returned so tests can observe cleared/updated values.
    stored_setup_data = setup_data if setup_data is not None else {}
    config.setup_data = stored_setup_data

    def _set_setup_value(protocol_id: str, key: str, value: object, **_kwargs: object) -> None:
        assert protocol_id == PLAYER_ID
        stored_setup_data[key] = value

    provider.mass.config.set_protocol_setup_value.side_effect = _set_setup_value
    provider.mass.config.decrypt_string.side_effect = lambda value: value
    provider.mass.config.encrypt_string.side_effect = lambda value: value
    # raw player config values live in their own store (individual tests override
    # this); without it they would read back as (truthy) mocks
    provider.mass.config.get_player_value.side_effect = lambda _player_id, _key, default=None: (
        default
    )
    provider.mass.config.get_protocol_value.side_effect = lambda _player_id, _key, default=None: (
        default
    )
    # Real Companion services advertise the flags under the mixed-case key
    # "rpFl"; zeroconf preserves TXT key casing as sent on the wire.
    companion_info = (
        _service_info(
            COMPANION_DISCOVERY_TYPE,
            properties={"rpFl": companion_flags},
        )
        if companion_flags is not None
        else None
    )
    return AirPlayControlPlayer(
        provider=provider,
        protocol_id=PLAYER_ID,
        raop_discovery_info=None,
        airplay_discovery_info=_service_info(
            AIRPLAY_DISCOVERY_TYPE,
            properties={
                "deviceid": DEVICE_ID,
                "features": AP2_FEATURES,
                "model": "AppleTV11,1" if "TV" in model else "AudioAccessory5,1",
                "osvers": "26.0",
            },
        ),
        companion_discovery_info=companion_info,
        mrp_discovery_info=None,
        address="192.168.1.10",
        display_name="Test Apple Device",
        manufacturer="Apple",
        model=model,
        initial_volume=25,
    )


def test_player_models_report_their_role() -> None:
    """A generic endpoint is an audio protocol, a control-capable one the native protocol."""
    provider = MagicMock()
    generic = GenericAirPlayPlayer(
        provider=provider,
        protocol_id="generic",
        raop_discovery_info=None,
        airplay_discovery_info=None,
        address="192.168.1.20",
        display_name="Generic",
        manufacturer="Receiver",
        model="Receiver",
    )
    controlled = _make_control_player()

    assert generic.role == ProtocolRole.AUDIO
    assert controlled.role == ProtocolRole.NATIVE
    assert generic.type == controlled.type == PlayerType.PLAYER


@pytest.mark.parametrize(
    ("flags", "supported"),
    [
        ("0x367A2", True),
        ("0x367A6", False),
        ("0x62792", False),
        ("invalid", False),
    ],
)
def test_companion_pairing_follows_advertised_flags(flags: str, supported: bool) -> None:
    """Only a Companion service advertising PIN pairing is offered for setup."""
    player = _make_control_player(companion_flags=flags)

    assert player.companion_pairing_supported is supported
    # Pairability alone never advertises POWER: without stored credentials or a
    # connected control channel the command could not be served.
    assert PlayerFeature.POWER not in player.supported_features
    assert PlayerFeature.NEXT_PREVIOUS not in player.supported_features


def test_playback_state_churn_does_not_force_control_reconnect() -> None:
    """A receiver toggling volatile TXT state must not change the reconnect signature."""
    idle = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        properties={"deviceid": DEVICE_ID, "pk": "device-key", "flags": "0x4", "pgid": "idle"},
    )
    # Same device while receiving a stream: only the session `flags` bit and the group differ.
    streaming = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        properties={"deviceid": DEVICE_ID, "pk": "device-key", "flags": "0x404", "pgid": "session"},
    )
    assert AirPlayControlPlayer._service_signature(idle) == AirPlayControlPlayer._service_signature(
        streaming
    )

    # TXT keys are case-insensitive (RFC 6763): re-casing keys is not a change.
    recased = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        properties={"DeviceID": DEVICE_ID, "PK": "device-key", "Flags": "0x4"},
    )
    assert AirPlayControlPlayer._service_signature(idle) == AirPlayControlPlayer._service_signature(
        recased
    )

    # A change to a connection-relevant field still forces a reconnect.
    rekeyed = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        properties={"deviceid": DEVICE_ID, "pk": "rotated-key", "flags": "0x4"},
    )
    assert AirPlayControlPlayer._service_signature(idle) != AirPlayControlPlayer._service_signature(
        rekeyed
    )


@pytest.mark.parametrize(
    ("service_type", "rotating_keys"),
    [
        (AIRPLAY_DISCOVERY_TYPE, ("btaddr",)),
        (COMPANION_DISCOVERY_TYPE, ("rpAD", "rpBA", "rpHA", "rpHI", "rpHN")),
    ],
)
def test_rotating_privacy_ids_do_not_force_control_reconnect(
    service_type: str, rotating_keys: tuple[str, ...]
) -> None:
    """The privacy identifiers Apple devices rotate must not change the reconnect signature."""
    before = _service_info(
        service_type, properties={"rpFl": "0x36782"} | dict.fromkeys(rotating_keys, "1")
    )
    after = _service_info(
        service_type, properties={"rpFl": "0x36782"} | dict.fromkeys(rotating_keys, "2")
    )

    assert AirPlayControlPlayer._service_signature(before) == (
        AirPlayControlPlayer._service_signature(after)
    )


def test_power_feature_requires_credentials_or_connection() -> None:
    """POWER is advertised for stored Companion credentials or a live channel."""
    paired = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})
    assert PlayerFeature.POWER in paired.supported_features

    connected = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    connected._companion_device = device
    assert PlayerFeature.POWER in connected.supported_features


def test_power_feature_skips_transient_mrp_tunnels() -> None:
    """A transient MRP tunnel does not count as real power control."""
    # pyatv reports TurnOn/TurnOff as available on every MRP connection, but a HomePod
    # reached over the transient tunnel cannot act on them and derives its power state
    # from logicalDeviceCount, which does not count AirPlay audio sessions.
    homepod = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    assert homepod._uses_transient_mrp is True

    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    homepod._mrp_device = device

    assert PlayerFeature.POWER not in homepod.supported_features


async def test_power_command_refuses_transient_mrp_tunnels() -> None:
    """A power command never reaches a tunnel that cannot serve it."""
    homepod = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    homepod._mrp_device = device

    with pytest.raises(PlayerCommandFailed):
        await homepod.power(True)

    device.power.turn_on.assert_not_called()


async def test_power_waits_for_the_control_connection_being_made() -> None:
    """A power command while the stored pairing still connects is served once it connects."""
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    device.power.turn_on = AsyncMock(
        side_effect=lambda: player._handle_power_update("companion", PowerState.On)
    )
    connecting = asyncio.Event()
    connected = asyncio.Event()

    async def _connect() -> bool:
        connecting.set()
        await connected.wait()
        player._companion_device = device
        return False

    with patch.object(player, "_connect_control_services", side_effect=_connect):
        connection = _start_connection(player)
        await connecting.wait()
        power = asyncio.create_task(player.power(True))
        await asyncio.sleep(0)
        assert not power.done()

        connected.set()
        await asyncio.wait_for(power, 1)
        await connection

    device.power.turn_on.assert_awaited_once()
    assert player.powered is True


async def test_power_follows_a_forced_reconnect_while_it_waits() -> None:
    """A power command waiting on a pass that a forced reconnect replaces waits for the new one."""
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    device.power.turn_on = AsyncMock(
        side_effect=lambda: player._handle_power_update("companion", PowerState.On)
    )
    replaced = asyncio.Event()
    connected = asyncio.Event()

    async def _connect() -> bool:
        if not replaced.is_set():
            replaced.set()
            # the forced reconnect cancels this first pass
            await asyncio.Event().wait()
        await connected.wait()
        player._companion_device = device
        return False

    with patch.object(player, "_connect_control_services", side_effect=_connect):
        _start_connection(player)
        power = asyncio.create_task(player.power(True))
        await asyncio.sleep(0)
        player._schedule_connection(force=True)
        for _ in range(3):
            await asyncio.sleep(0)
        assert not power.done()

        connected.set()
        await asyncio.wait_for(power, 1)

    device.power.turn_on.assert_awaited_once()


async def test_power_waits_for_the_pass_a_dropped_channel_starts() -> None:
    """A channel that drops during a pass starts the next one, which a power command waits for."""
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    device.power.turn_on = AsyncMock(
        side_effect=lambda: player._handle_power_update("companion", PowerState.On)
    )
    first_pass = asyncio.Event()
    connected = asyncio.Event()
    passes = 0

    async def _connect() -> bool:
        nonlocal passes
        passes += 1
        if passes == 1:
            await first_pass.wait()
            # a channel that came up dropped again before the pass ended
            player._reconnect_wakeup.set()
            return True
        await connected.wait()
        player._companion_device = device
        return False

    with patch.object(player, "_connect_control_services", side_effect=_connect):
        _start_connection(player)
        power = asyncio.create_task(player.power(True))
        await asyncio.sleep(0)
        first_pass.set()
        for _ in range(3):
            await asyncio.sleep(0)
        assert not power.done()

        connected.set()
        await asyncio.wait_for(power, 1)

    device.power.turn_on.assert_awaited_once()


async def test_power_fails_right_away_without_a_connection_being_made() -> None:
    """Without a connection pass running, an unavailable power control fails at once."""
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})

    with pytest.raises(PlayerCommandFailed):
        await asyncio.wait_for(player.power(True), 1)


@pytest.mark.parametrize("ending", ["failed", "cancelled"])
async def test_power_fails_once_a_connection_pass_ends_without_power_control(
    ending: str,
) -> None:
    """A power command waiting on a pass that connects nothing fails as soon as it ends."""
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})
    connecting = asyncio.Event()
    failing = asyncio.Event()

    async def _connect() -> bool:
        connecting.set()
        await failing.wait()
        return True

    with patch.object(player, "_connect_control_services", side_effect=_connect):
        task = _start_connection(player)
        await connecting.wait()
        power = asyncio.create_task(player.power(True))
        await asyncio.sleep(0)
        assert not power.done()

        if ending == "cancelled":
            task.cancel()
        else:
            failing.set()
        with pytest.raises(PlayerCommandFailed):
            await asyncio.wait_for(power, 1)
        # a failed pass leaves the loop waiting out its backoff
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def _start_connection(player: AirPlayControlPlayer) -> asyncio.Task[None]:
    """Start the connection loop of a player as an eager task, as mass.create_task does."""
    cast("MagicMock", player.mass.create_task).side_effect = lambda coro, **_: asyncio.Task(
        coro, eager_start=True
    )
    player._schedule_connection()
    assert player._connection_task is not None
    return player._connection_task


def test_native_transport_features_follow_live_capabilities() -> None:
    """External next/previous controls are advertised only while available."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.Next

    player._companion_device = device

    assert PlayerFeature.NEXT_PREVIOUS in player.supported_features


async def test_pairing_moved_out_of_config_entries() -> None:
    """Pairing and credentials are handled by the setup flow, not by config entries."""
    # even with stored credentials, no pairing action/credential entry is emitted:
    # the interactive setup flow owns pairing and stores creds in setup_data.
    player = _make_control_player(
        setup_data={
            CONF_COMPANION_CREDENTIALS: "companion-creds",
            CONF_MRP_CREDENTIALS: "mrp-creds",
            CONF_NATIVE_MRP_CREDENTIALS: "native-creds",
        }
    )

    entries = await player.get_config_entries()
    keys = {entry.key for entry in entries}

    assert CONF_COMPANION_CREDENTIALS not in keys
    assert CONF_MRP_CREDENTIALS not in keys
    assert CONF_NATIVE_MRP_CREDENTIALS not in keys
    assert not any("pairing" in key for key in keys)
    # the run_setup_flow override is what drives the pairing now
    assert type(player).run_setup_flow is not AirPlayPlayer.run_setup_flow


def test_mute_feature_follows_available_control_path() -> None:
    """Mute is available only for an active stream or native absolute volume."""
    player = _make_control_player()
    assert PlayerFeature.VOLUME_MUTE not in player.supported_features

    player.stream = MagicMock(running=True)
    assert PlayerFeature.VOLUME_MUTE in player.supported_features

    player.stream = None
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.SetVolume
    player._mrp_device = device
    assert PlayerFeature.VOLUME_MUTE in player.supported_features


async def test_native_mute_zeros_and_restores_volume() -> None:
    """Native mute emulation restores the previous absolute volume."""
    player = _make_control_player()
    player._attr_volume_level = 42
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.SetVolume
    device.audio.set_volume = AsyncMock()
    player._mrp_device = device

    await player.volume_mute(True)
    mute_state_after_mute = player.volume_muted
    assert mute_state_after_mute is True
    assert player.volume_level == 42
    device.audio.set_volume.assert_awaited_once_with(0)

    device.audio.set_volume.reset_mock()
    await player.volume_mute(False)
    mute_state_after_unmute = player.volume_muted
    assert mute_state_after_unmute is False
    device.audio.set_volume.assert_awaited_once_with(42)


def test_duplicate_native_volume_update_is_ignored() -> None:
    """Repeated native volume events do not rewrite config or player state."""
    player = _make_control_player()
    player._attr_volume_level = 42
    player._attr_volume_muted = False

    with patch.object(player, "update_state") as update_state:
        player._handle_volume_update("companion", 42)

    cast("MagicMock", player.mass.config).set_protocol_value.assert_not_called()
    update_state.assert_not_called()


def test_native_volume_update_ignored_while_streaming() -> None:
    """Native volume reports never overwrite the volume of a running stream."""
    # volume_set routes to the stream while streaming and leaves the native device
    # volume alone, so a report about that separate knob must not clobber (or persist)
    # the level the user just set.
    player = _make_control_player()
    player.stream = MagicMock(running=True)
    player._attr_volume_level = 62
    player._attr_volume_muted = False

    with patch.object(player, "update_state") as update_state:
        player._handle_volume_update("mrp", 10)

    assert player.volume_level == 62
    assert player.volume_muted is False
    cast("MagicMock", player.mass.config).set_protocol_value.assert_not_called()
    update_state.assert_not_called()


def test_transient_mrp_volume_report_never_latches_mute() -> None:
    """A transient MRP tunnel never mutes the player or rewrites its volume."""
    # A muted player skips the stream volume command, so a phantom mute learned while
    # idle would silently stop every later volume change from reaching the device.
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    assert player._uses_transient_mrp is True
    player.stream = MagicMock(running=False)
    player._attr_volume_level = 62
    player._attr_volume_muted = False

    with patch.object(player, "update_state") as update_state:
        player._handle_volume_update("mrp", 0)

    assert player.volume_muted is False
    assert player.volume_level == 62
    cast("MagicMock", player.mass.config).set_protocol_value.assert_not_called()
    update_state.assert_not_called()


@pytest.mark.parametrize("muted", [False, True], ids=["audible", "muted"])
@pytest.mark.parametrize("streaming", [False, True], ids=["idle", "streaming"])
def test_transient_mrp_volume_report_follows_the_homepod(streaming: bool, muted: bool) -> None:
    """A level a HomePod reports over its transient MRP tunnel is taken over, never sent back."""
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    assert player._uses_transient_mrp is True
    assert player._companion_device is None
    player.stream = MagicMock(running=streaming)
    player._attr_volume_level = 62
    player._attr_volume_muted = muted

    with patch.object(player, "update_state"):
        player._handle_volume_update("mrp", 30)

    assert player.volume_muted is False
    assert player.volume_level == 30
    cast("MagicMock", player.mass.config).set_protocol_value.assert_called_once_with(
        PLAYER_ID, CONF_STORED_VOLUME, 30
    )
    cast("MagicMock", player.provider).bridge_manager.sync_volume.assert_called_with(PLAYER_ID)
    player.stream.send_cli_command.assert_not_called()


def test_homepod_echo_of_our_own_volume_is_ignored_while_streaming() -> None:
    """A level a HomePod echoes back while a later one was sent already does not win."""
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    player.stream = MagicMock(running=True)
    player._attr_volume_level = 40
    player._attr_volume_muted = False

    with patch("music_assistant.providers.airplay.player.time.time", return_value=100.0):
        player.suppress_volume_reports(2)
        player._handle_volume_update("mrp", 30)
    assert player.volume_level == 40

    with (
        patch("music_assistant.providers.airplay.player.time.time", return_value=102.0),
        patch.object(player, "update_state"),
    ):
        player._handle_volume_update("mrp", 30)
    assert player.volume_level == 30


def test_homepod_volume_reports_can_be_ignored_while_streaming() -> None:
    """The setting to ignore the volume reports of a device covers a streaming HomePod."""
    player = _make_control_player(
        model="HomePod Mini",
        companion_flags="0x62792",
        config_values={CONF_IGNORE_VOLUME: True},
    )
    player.stream = MagicMock(running=True)
    player._attr_volume_level = 62

    player._handle_volume_update("mrp", 30)

    assert player.volume_level == 62


@pytest.mark.parametrize("muted", [False, True], ids=["audible", "muted"])
def test_a_zero_a_streaming_homepod_reports_changes_nothing(muted: bool) -> None:
    """A 0 a HomePod reports while it streams leaves the level and the mute alone."""
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    player.stream = MagicMock(running=True)
    player._attr_volume_level = 62
    player._attr_volume_muted = muted

    with patch.object(player, "update_state") as update_state:
        player._handle_volume_update("mrp", 0)

    assert player.volume_muted is muted
    assert player.volume_level == 62
    update_state.assert_not_called()


def test_mrp_volume_report_is_ignored_while_companion_owns_the_volume() -> None:
    """An MRP level is ignored while Companion, which owns the volume, is connected."""
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    player.stream = MagicMock(running=False)
    player._companion_device = MagicMock(spec=AppleTV)
    player._attr_volume_level = 62

    with patch.object(player, "update_state"):
        player._handle_volume_update("mrp", 30)

    assert player.volume_level == 62


def test_native_volume_update_applies_when_idle() -> None:
    """Native volume reports still drive player state while no stream is running."""
    player = _make_control_player()
    player.stream = MagicMock(running=False)
    player._attr_volume_level = 62
    player._attr_volume_muted = False

    with patch.object(player, "update_state") as update_state:
        player._handle_volume_update("companion", 10)

    assert player.volume_level == 10
    update_state.assert_called_once()


@pytest.mark.parametrize(
    ("source", "reported", "expected"),
    [("companion", 10, (10, False)), ("command", 0, (62, True))],
    ids=["level", "mute"],
)
def test_native_volume_update_reaches_the_sendspin_bridge(
    source: str, reported: int, expected: tuple[int, bool]
) -> None:
    """A level the device reports, or a native mute, reaches the bridge as well."""
    player = _make_control_player()
    player.stream = MagicMock(running=False)
    player._attr_volume_level = 62
    player._attr_volume_muted = False
    seen: list[tuple[int | None, bool | None]] = []
    bridge_manager = cast("MagicMock", player.provider).bridge_manager
    bridge_manager.sync_volume.side_effect = lambda _protocol_id: seen.append(
        (player.volume_level, player.volume_muted)
    )

    with patch.object(player, "update_state"):
        player._handle_volume_update(source, reported)

    assert seen == [expected]
    bridge_manager.sync_volume.assert_called_with(PLAYER_ID)


@pytest.mark.parametrize("source", ["companion", "mrp"])
def test_a_zero_the_device_reports_itself_is_not_a_mute(source: str) -> None:
    """A native volume of 0 the device reports leaves the level and the mute alone."""
    player = _make_control_player()
    player.stream = MagicMock(running=False)
    player._attr_volume_level = 62
    player._attr_volume_muted = False

    with patch.object(player, "update_state") as update_state:
        player._handle_volume_update(source, 0)

    assert player.volume_muted is False
    assert player.volume_level == 62
    cast("MagicMock", player.mass.config).set_protocol_value.assert_not_called()
    cast("MagicMock", player.provider).bridge_manager.sync_volume.assert_not_called()
    update_state.assert_not_called()


@pytest.mark.parametrize("unmute", ["command", "report"])
async def test_only_a_native_mute_of_our_own_latches_and_an_unmute_clears_it(unmute: str) -> None:
    """A native mute stays latched through a 0 the device echoes, until an unmute or a level."""
    player = _make_control_player()
    player.stream = MagicMock(running=False)
    player._attr_volume_level = 42
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.SetVolume
    device.audio.set_volume = AsyncMock()
    player._companion_device = device

    with patch.object(player, "update_state"):
        await player.volume_mute(True)
        player._handle_volume_update("companion", 0)
        muted_after_echo = player.volume_muted
        if unmute == "command":
            await player.volume_mute(False)
        else:
            player._handle_volume_update("companion", 30)

    assert muted_after_echo is True
    assert player.volume_muted is False
    assert player.volume_level == (42 if unmute == "command" else 30)


async def test_a_zero_reported_by_a_plain_apple_tv_leaves_its_later_room_audible() -> None:
    """
    An Apple TV reporting 0 while its audio goes to the TV plays its room at the room level.

    Back as the carrier of a set, its speakers start their streams at the level of the set.
    """
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "credentials"})
    player.stream = MagicMock(running=False)
    player._attr_volume_level = 62
    player._attr_volume_muted = False
    with patch.object(player, "update_state"):
        player._handle_volume_update("companion", 0)

    set_txt = {"psgid": "3F2A9C1E", "psgsz": "2", "psgtp": "1", "gpn": "Study"}
    cast("MagicMock", player.airplay_discovery_info).decoded_properties.update(
        set_txt | {"pgmid": "0"}
    )
    provider = cast("MagicMock", player.provider)
    provider.get_set_carrier.return_value = player
    speaker = AirPlaySpeaker(
        provider=provider,
        protocol_id="apaabbccddee01",
        raop_discovery_info=None,
        airplay_discovery_info=_service_info(
            AIRPLAY_DISCOVERY_TYPE,
            properties={"deviceid": "AA:BB:CC:DD:EE:01", "features": AP2_FEATURES}
            | set_txt
            | {"pgmid": "1"},
            address="192.168.1.11",
        ),
        address="192.168.1.11",
        display_name="HomePod Study",
        manufacturer="Apple",
        model="HomePod",
    )
    stream = MagicMock(player=speaker, send_cli_command=AsyncMock(return_value=True))

    assert player.carries_set
    assert speaker.owner is player
    await AirPlayStream._send_current_volume(stream)

    stream.send_cli_command.assert_awaited_once_with("VOLUME=62")


def test_control_pairing_is_optional_and_never_requires_setup() -> None:
    """Optional control pairing never marks the player as requiring setup."""
    # needs_setup makes a player unavailable for playback, so it must only
    # reflect the streaming requirements: an Apple TV streams fine without
    # Companion/MRP credentials and pairing is offered in its settings instead.
    player = _make_control_player()
    assert player.companion_pairing_supported is True
    assert player.mrp_pairing_supported is True
    assert player.needs_setup is False

    homepod = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    assert homepod.companion_pairing_supported is False
    assert homepod.mrp_pairing_supported is False
    assert homepod.needs_setup is False


async def test_unpaired_apple_tv_never_attempts_control_connection() -> None:
    """An Apple TV without stored credentials is never connected (or paired)."""
    # An unsolicited connect would run pyatv's transient pair-setup, which makes
    # an Apple TV display the AirPlay pairing dialog. Regression test for the
    # spontaneous pairing popups: no credentials means no connection attempt,
    # also while the Companion record is still undiscovered.
    for companion_flags in ("0x367A2", None):
        player = _make_control_player(companion_flags=companion_flags)
        with patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
        ) as connect:
            assert await player._connect_companion() is False
            assert await player._connect_mrp() is False
        connect.assert_not_awaited()

    # Apple TV detection reads the TXT model key case-insensitively as well.
    player = _make_control_player(companion_flags=None)
    assert player.airplay_discovery_info is not None
    properties = player.airplay_discovery_info.decoded_properties
    properties["Model"] = properties.pop("model")
    with patch(
        "music_assistant.providers.airplay.control_player.pyatv.connect",
    ) as connect:
        assert await player._connect_mrp() is False
    connect.assert_not_awaited()


async def test_play_media_wakes_device_before_starting_stream() -> None:
    """A sleeping controlled device receives wake before the AirPlay stream starts."""
    player = _make_control_player()
    player._attr_powered = False
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    events: list[str] = []

    async def _turn_on() -> None:
        events.append("wake")
        player._handle_power_update("companion", PowerState.On)

    async def _play_media(_player: AirPlayPlayer, _media: PlayerMedia) -> None:
        events.append("stream")

    device.power.turn_on = AsyncMock(side_effect=_turn_on)
    player._companion_device = device

    with patch.object(AirPlayPlayer, "play_media", side_effect=_play_media, autospec=True):
        await player.play_media(MagicMock(spec=PlayerMedia))

    assert events == ["wake", "stream"]


async def test_stop_routes_stale_stream_to_external_playback() -> None:
    """A stopped AirPlay stream does not block native playback control."""
    player = _make_control_player()
    player.stream = MagicMock(running=False)
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.Stop
    device.remote_control.stop = AsyncMock()
    player._mrp_device = device

    with patch.object(AirPlayPlayer, "stop", new=AsyncMock()) as stop_stream:
        await player.stop()

    stop_stream.assert_not_awaited()
    device.remote_control.stop.assert_awaited_once()


def test_power_off_update_tracks_sleep_state() -> None:
    """A Companion power-off update clears stale playback state."""
    player = _make_control_player()
    player.stream = MagicMock(running=False)
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_active_source = "external"
    player._attr_current_media = MagicMock()

    with patch.object(player, "update_state") as update_state:
        player._handle_power_update("companion", PowerState.Off)
        assert player.powered is False
        assert player.playback_state == PlaybackState.IDLE
        assert player.active_source is None
        assert player.current_media is None

        update_state.assert_called_once()


def test_power_off_update_ignored_while_streaming() -> None:
    """A device streaming from Music Assistant is never marked powered off."""
    # MRP derives power from logicalDeviceCount, which does not count AirPlay audio
    # sessions, so a playing HomePod reports PowerState.Off. Acting on that would
    # strand the player as "off" and trip the auto-ungroup in the players controller.
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    player.stream = MagicMock(running=True)
    player._attr_powered = True
    player._power_on_event.set()
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_active_source = "airplay"

    with patch.object(player, "update_state") as update_state:
        player._handle_power_update("mrp", PowerState.Off)

    assert player.powered is True
    assert player._power_on_event.is_set()
    assert player.playback_state == PlaybackState.PLAYING
    assert player.active_source == "airplay"
    update_state.assert_not_called()


def test_power_on_update_tracks_awake_state() -> None:
    """A Companion power-on update confirms that the device is awake."""
    player = _make_control_player()

    with patch.object(player, "update_state") as update_state:
        player._handle_power_update("companion", PowerState.On)

    assert player.powered is True
    assert player._power_on_event.is_set()
    update_state.assert_called_once()


def test_mrp_updates_external_source_and_media() -> None:
    """MRP now-playing pushes expose the active app and external media."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.metadata.app = App("Music", "com.apple.Music")
    player._mrp_device = device
    playing = Playing(
        media_type=PyatvMediaType.Music,
        device_state=DeviceState.Playing,
        title="External track",
        artist="Artist",
        album="Album",
        total_time=180,
        position=12,
        content_identifier="external-track",
    )

    with patch.object(player, "update_state"):
        player._handle_playing_update(playing)

    assert player.playback_state == PlaybackState.PLAYING
    assert player.active_source == "com.apple.Music"
    assert player.current_media is not None
    assert player.current_media.media_type == MediaType.TRACK
    assert player.current_media.title == "External track"
    assert player.current_media.elapsed_time == 12
    assert player.source_list[0].name == "Music"


def test_mrp_update_publishes_external_artwork() -> None:
    """MRP artwork is exposed as a cached Music Assistant image-proxy URL."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.Artwork
    device.metadata.app = App("NLZIET", "nl.nlziet")
    artwork_id = "https://artwork.example/{w}x{h}/cover"
    device.metadata.artwork_id = artwork_id
    player._mrp_device = device

    with (
        patch.object(player, "update_state"),
        patch.object(
            player.mass.metadata,
            "get_image_url",
            return_value="http://mass/imageproxy/artwork",
        ) as get_image_url,
    ):
        player._handle_playing_update(
            Playing(device_state=DeviceState.Playing, title="De Eindmusical")
        )

    assert player.current_media is not None
    assert player.current_media.image_url == "http://mass/imageproxy/artwork"
    image = get_image_url.call_args.args[0]
    assert image == MediaItemImage(
        type=ImageType.THUMB,
        path=f"{EXTERNAL_ARTWORK_PATH_PREFIX}/{PLAYER_ID}/{artwork_id}",
        provider="airplay",
        remotely_accessible=False,
    )


def test_mrp_update_refreshes_existing_app_name() -> None:
    """A late app name replaces the bundle id on an existing source."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.features.in_state.return_value = False
    device.metadata.app = App(None, "nl.nlziet")
    player._mrp_device = device
    playing = Playing(device_state=DeviceState.Playing, title="De Eindmusical")

    with patch.object(player, "update_state"):
        player._handle_playing_update(playing)
        device.metadata.app = App("NLZIET", "nl.nlziet")
        player._handle_playing_update(playing)

    assert len(player.source_list) == 1
    assert player.source_list[0].name == "NLZIET"


async def test_airplay_provider_resolves_only_current_external_artwork() -> None:
    """The image proxy can retrieve current MRP artwork but not stale artwork."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.Artwork
    artwork_id = "https://artwork.example/{w}x{h}/cover"
    device.metadata.artwork_id = artwork_id
    device.metadata.artwork = AsyncMock(
        return_value=ArtworkInfo(b"artwork-bytes", "image/jpeg", 512, 288)
    )
    player._mrp_device = device
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider.mass.players.get_protocol.return_value = player
    artwork_path = f"{EXTERNAL_ARTWORK_PATH_PREFIX}/{PLAYER_ID}/{artwork_id}"

    assert await provider.resolve_image(artwork_path) == b"artwork-bytes"

    device.metadata.artwork_id = "replacement-artwork"
    with pytest.raises(MediaNotFoundError):
        await provider.resolve_image(artwork_path)


def _image_response(status: int) -> MagicMock:
    """
    Create the response context of an image request.

    :param status: The HTTP status the image server answers with.
    """
    response = MagicMock(status=status, headers={"content-type": "image/png"})
    response.read = AsyncMock(return_value=b"cover")
    context = MagicMock()
    context.__aenter__.return_value = response
    return context


async def test_external_artwork_loads_from_an_apple_artwork_url_template() -> None:
    """Artwork of an AirPlay session on a HomePod loads from Apple's image server."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.Artwork
    content = ContentItemMetadata()
    content.artworkAvailable = True
    content.artworkIdentifier = "https://is1-ssl.mzstatic.com/image/thumb/a.jpg/{w}x{h}bb.{f}"
    psm = MagicMock()
    psm.playing = SimpleNamespace(metadata=content, location=0, item_identifier="item")
    # the HomePod answers the playback queue request without artwork data
    psm.protocol.send_and_receive = AsyncMock(return_value=ProtocolMessage())
    image_server = MagicMock()
    # Apple's image server refuses a dimension of 999999
    image_server.get.side_effect = lambda url: _image_response(400 if "999999" in url else 200)
    device.metadata = MrpMetadata(psm.protocol, psm, "id", image_server)
    player._mrp_device = device

    assert await player.async_get_external_artwork(content.artworkIdentifier) == b"cover"


def test_mrp_update_without_app_uses_generic_source() -> None:
    """MRP playback without app metadata uses the generic Apple source."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.metadata.app = None
    player._mrp_device = device

    with patch.object(player, "update_state"):
        player._handle_playing_update(
            Playing(device_state=DeviceState.Playing, title="External media")
        )

    assert player.active_source == "airplay_control"
    assert player.current_media is not None
    assert player.current_media.title == "External media"
    assert player.source_list[0].name == "AirPlay device"


def test_mrp_idle_update_clears_external_media() -> None:
    """An MRP idle update clears the previous external source and media."""
    player = _make_control_player()
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_active_source = "com.apple.Music"
    player._attr_current_media = MagicMock()

    with patch.object(player, "update_state"):
        player._handle_playing_update(Playing(device_state=DeviceState.Idle))

    assert player.playback_state == PlaybackState.IDLE
    assert player.active_source is None
    assert player.current_media is None


def test_mrp_loading_snapshot_without_playback_stays_idle() -> None:
    """A Loading snapshot on an idle player maps to idle, not playing."""
    # HomePods can hold a stale Loading session (with the cached metadata of a
    # long-dead AirPlay sender) for days; trusting it would show an eternal
    # "playing" at position 0.
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.metadata.app = App("Music", "com.apple.Music")
    player._mrp_device = device
    playing = Playing(
        media_type=PyatvMediaType.Music,
        device_state=DeviceState.Loading,
        title="King of Spain",
        total_time=209,
        position=0,
    )

    with patch.object(player, "update_state"):
        player._handle_playing_update(playing)

    assert player.playback_state == PlaybackState.IDLE
    assert player.active_source is None
    assert player.current_media is None


def test_mrp_loading_update_during_playback_goes_idle() -> None:
    """A Loading update ends external playback, also of the app that was playing."""
    # a HomePod dropped from an iPhone's AirPlay session reports Loading with the
    # last track of that session and sends nothing after it
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.metadata.app = App("Music", "com.apple.Music")
    player._mrp_device = device
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_active_source = "com.apple.Music"
    player._attr_current_media = MagicMock()

    with patch.object(player, "update_state"):
        player._handle_playing_update(
            Playing(device_state=DeviceState.Loading, title="Last track", position=12)
        )

    assert player.playback_state == PlaybackState.IDLE
    assert player.active_source is None
    assert player.current_media is None


def test_mrp_idle_update_of_active_app_keeps_it_paused() -> None:
    """An app that reports Idle while it stays the active source is shown as paused."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    device.metadata.app = App("Netflix", "com.netflix.Netflix")
    player._mrp_device = device
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_active_source = "com.netflix.Netflix"

    with patch.object(player, "update_state"):
        player._handle_playing_update(Playing(device_state=DeviceState.Idle, title="Episode 1"))

    assert player.playback_state == PlaybackState.PAUSED
    assert player.active_source == "com.netflix.Netflix"
    assert player.current_media is not None
    assert player.current_media.title == "Episode 1"


async def test_disconnect_control_services_clears_external_state() -> None:
    """A forced teardown drops the external snapshot owned by the closed MRP link."""
    # _handle_connection_closed ignores the late close callback for a device
    # that was already detached, so the teardown itself must clear the snapshot.
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    player._mrp_device = device
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_active_source = "com.apple.Music"
    player._attr_current_media = MagicMock()

    with patch.object(player, "update_state"):
        await player._disconnect_control_services()

    assert player.playback_state == PlaybackState.IDLE
    assert player.active_source is None
    assert player.current_media is None


def test_lost_mrp_connection_clears_external_state() -> None:
    """Losing MRP playback monitoring clears the last external snapshot."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    player._mrp_device = device
    player._attr_playback_state = PlaybackState.PAUSED
    player._attr_active_source = "com.netflix.Netflix"
    player._attr_current_media = MagicMock()

    with (
        patch.object(player, "update_state"),
        patch.object(player, "_schedule_connection") as schedule_connection,
    ):
        player._handle_connection_closed("mrp", device)

    assert player.playback_state == PlaybackState.IDLE
    assert player.active_source is None
    assert player.current_media is None
    schedule_connection.assert_called_once()


def test_failed_mrp_push_updates_clear_external_state() -> None:
    """A dropped MRP push updater clears the last external snapshot."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    player._mrp_device = device
    player._attr_playback_state = PlaybackState.PAUSED
    player._attr_active_source = "com.netflix.Netflix"
    player._attr_current_media = MagicMock()

    with (
        patch.object(player, "update_state"),
        patch.object(player, "_schedule_connection"),
    ):
        player._handle_push_error(device, RuntimeError("push failed"))

    assert player.playback_state == PlaybackState.IDLE
    assert player.active_source is None
    assert player.current_media is None


def test_lost_mrp_connection_keeps_streaming_state() -> None:
    """A lost MRP connection never overrules the state owned by our own stream."""
    player = _make_control_player()
    player.stream = MagicMock(running=True)
    device = MagicMock(spec=AppleTV)
    player._mrp_device = device
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_active_source = "com.netflix.Netflix"
    media = MagicMock()
    player._attr_current_media = media

    with (
        patch.object(player, "update_state"),
        patch.object(player, "_schedule_connection"),
    ):
        player._handle_connection_closed("mrp", device)

    assert player.playback_state == PlaybackState.PLAYING
    assert player.active_source == "com.netflix.Netflix"
    assert player.current_media is media


def test_lost_companion_connection_keeps_external_state() -> None:
    """External playback comes from MRP only, so a Companion drop leaves it alone."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    player._companion_device = device
    player._mrp_device = MagicMock(spec=AppleTV)
    player._attr_playback_state = PlaybackState.PAUSED
    player._attr_active_source = "com.netflix.Netflix"

    with (
        patch.object(player, "update_state"),
        patch.object(player, "_schedule_connection"),
    ):
        player._handle_connection_closed("companion", device)

    assert player.playback_state == PlaybackState.PAUSED
    assert player.active_source == "com.netflix.Netflix"


@pytest.mark.parametrize("source", ["companion", "mrp"])
def test_lost_connection_closes_pyatv_facade(source: str) -> None:
    """A dropped connection closes the facade instead of leaking its aiohttp session."""
    player = _make_control_player()
    device = MagicMock(spec=AppleTV)
    if source == "companion":
        player._companion_device = device
    else:
        player._mrp_device = device

    with (
        patch.object(player, "update_state"),
        patch.object(player, "_schedule_connection"),
    ):
        player._handle_connection_closed(source, device)

    device.close.assert_called_once_with()


def test_close_callback_for_detached_device_leaves_connection_alone() -> None:
    """A late callback for an already-replaced device never closes the live one."""
    player = _make_control_player()
    detached = MagicMock(spec=AppleTV)
    connected = MagicMock(spec=AppleTV)
    player._mrp_device = connected

    with (
        patch.object(player, "update_state"),
        patch.object(player, "_schedule_connection") as schedule_connection,
    ):
        player._handle_connection_closed("mrp", detached)

    detached.close.assert_not_called()
    connected.close.assert_not_called()
    assert player._mrp_device is connected
    schedule_connection.assert_not_called()


async def test_mrp_retry_does_not_recycle_connected_companion() -> None:
    """A failed MRP monitor leaves an active Companion control channel intact."""
    player = _make_control_player()
    player._companion_device = MagicMock(spec=AppleTV)

    with (
        patch.object(player, "_connect_mrp", new=AsyncMock(return_value=True)),
        patch.object(player, "_disconnect_control_services", new=AsyncMock()) as disconnect,
    ):
        assert await player._connect_control_services() is True

    disconnect.assert_not_awaited()


async def test_connection_retains_listener_references() -> None:
    """Pyatv listeners remain strongly referenced for the connection lifetime."""
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})
    device = MagicMock(spec=AppleTV)
    device.features.in_state.return_value = False

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect", return_value=device
        ),
        patch.object(player, "update_state"),
    ):
        assert await player._connect_companion() is False

    assert player._companion_listener is not None
    await player._disconnect_control_services()
    assert player._companion_listener is None


async def test_cancelled_connect_closes_the_device_it_creates() -> None:
    """A cancelled connect still closes the device it ends up with."""
    player = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "companion-creds"})
    device = MagicMock(spec=AppleTV)
    started = asyncio.Event()
    connected = asyncio.Event()

    async def _connect(*_args: object, **_kwargs: object) -> AppleTV:
        started.set()
        await connected.wait()
        return device

    with patch(
        "music_assistant.providers.airplay.control_player.pyatv.connect", side_effect=_connect
    ):
        task = asyncio.create_task(player._connect_companion())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        connected.set()
        await asyncio.sleep(0.01)

    device.close.assert_called_once()
    assert player._companion_device is None


async def test_mrp_connection_uses_dedicated_pairing_credentials() -> None:
    """Playback monitoring connects with pyatv's complete AirPlay credentials."""
    credentials = "ltpk:ltsk:accessory-id:client-id"
    player = _make_control_player(setup_data={CONF_MRP_CREDENTIALS: credentials})
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: (
        feature == FeatureName.PushUpdates
    )
    device.metadata.playing = AsyncMock(return_value=Playing(device_state=DeviceState.Idle))

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            return_value=device,
        ) as connect,
        patch.object(player, "update_state"),
    ):
        assert await player._connect_mrp() is False

    assert connect.await_args is not None
    config = connect.await_args.args[0]
    service = config.get_service(Protocol.AirPlay)
    assert service is not None
    assert service.credentials == credentials
    assert connect.await_args.kwargs["session"] is player.mass.http_session
    assert player._mrp_state_listener is not None
    assert player._mrp_push_listener is not None


async def test_rejected_mrp_credentials_are_cleared() -> None:
    """Rejected MRP credentials return playback monitoring to setup state."""
    setup_data: dict[str, object] = {CONF_MRP_CREDENTIALS: "invalid-creds"}
    player = _make_control_player(setup_data=setup_data)

    with patch(
        "music_assistant.providers.airplay.control_player.pyatv.connect",
        side_effect=pyatv_exceptions.InvalidCredentialsError(),
    ):
        assert await player._connect_mrp() is False

    # the rejected credential is cleared from the player's setup_data
    assert setup_data[CONF_MRP_CREDENTIALS] is None


async def test_homepod_mrp_connection_uses_transient_credentials() -> None:
    """HomePod playback monitoring connects without persisted credentials."""
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: (
        feature == FeatureName.PushUpdates
    )
    device.metadata.playing = AsyncMock(return_value=Playing(device_state=DeviceState.Idle))

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            return_value=device,
        ) as connect,
        patch.object(player, "update_state"),
    ):
        assert await player._connect_mrp() is False

    assert connect.await_args is not None
    config = connect.await_args.args[0]
    service = config.get_service(Protocol.AirPlay)
    assert service is not None
    assert service.credentials is None


def _mrp_audio(
    answer: float | Exception, known_level: float = 0.0
) -> tuple[FacadeAudio, MagicMock]:
    """
    Create pyatv's audio interface of an MRP connection, and the protocol below it.

    :param answer: The level the device answers a volume request with, or the error raised.
    :param known_level: The level pyatv knows from a push.
    """
    protocol = MagicMock()
    protocol.device_info = messages.create(protobuf.DEVICE_INFO_MESSAGE)  # type: ignore[no-untyped-call]
    protobuf.extract_inner(protocol.device_info).deviceUID = "homepod-uid"
    if isinstance(answer, Exception):
        protocol.send_and_receive = AsyncMock(side_effect=answer)
    else:
        result = messages.create(protobuf.GET_VOLUME_RESULT_MESSAGE)  # type: ignore[no-untyped-call]
        protobuf.extract_inner(result).volume = answer
        protocol.send_and_receive = AsyncMock(return_value=result)
    mrp_audio = MrpAudio(protocol, MagicMock())
    mrp_audio._volume = known_level
    audio = FacadeAudio(CoreStateDispatcher())
    audio.register(mrp_audio, Protocol.MRP)
    return audio, protocol


async def test_a_homepod_asks_for_its_level_at_connect() -> None:
    """A HomePod is asked for its level at connect, as MRP only reports it once it changes."""
    player = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    player._attr_volume_level = 62
    device = MagicMock(spec=AppleTV)
    available = {FeatureName.PushUpdates, FeatureName.Volume}
    device.features.in_state.side_effect = lambda _state, feature: feature in available
    device.metadata.playing = AsyncMock(return_value=Playing(device_state=DeviceState.Idle))
    device.audio, _ = _mrp_audio(0.05)

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect", return_value=device
        ),
        patch.object(player, "update_state"),
    ):
        assert await player._connect_mrp() is False

    assert player.volume_level == 5


async def test_third_party_mrp_tunnel_is_forced_from_capabilities() -> None:
    """A third-party MRP tunnel is not blocked by pyatv's model allowlist."""
    player = _make_control_player(companion_flags=None)
    assert player.airplay_discovery_info is not None
    player.airplay_discovery_info.decoded_properties["model"] = "ThirdPartyReceiver1,1"
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: (
        feature == FeatureName.PushUpdates
    )
    device.metadata.playing = AsyncMock(return_value=Playing(device_state=DeviceState.Idle))

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            return_value=device,
        ) as connect,
        patch.object(player, "update_state"),
    ):
        assert await player._connect_mrp() is False

    assert connect.await_args is not None
    config = connect.await_args.args[0]
    storage = connect.await_args.kwargs["storage"]
    settings = await storage.get_settings(config)
    assert settings.protocols.airplay.mrp_tunnel == MrpTunnel.Force


async def test_native_mrp_connection_uses_advertised_service() -> None:
    """Native MRP monitoring connects directly to its advertised endpoint."""
    player = _make_control_player(companion_flags=None)
    player.mrp_discovery_info = _service_info(
        MRP_DISCOVERY_TYPE,
        properties={"SystemBuildVersion": "18A123"},
        address="192.168.1.30",
    )
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: (
        feature == FeatureName.PushUpdates
    )
    device.metadata.playing = AsyncMock(return_value=Playing(device_state=DeviceState.Idle))

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            return_value=device,
        ) as connect,
        patch.object(player, "update_state"),
    ):
        assert await player._connect_mrp() is False

    assert connect.await_args is not None
    config = connect.await_args.args[0]
    service = config.get_service(Protocol.MRP)
    assert service is not None
    assert service.port == player.mrp_discovery_info.port


def _make_homeview(setup_data: dict[str, object] | None = None) -> AirPlayControlPlayer:
    """Create a HomeView: it advertises the transient MRP tunnel, but refuses it."""
    player = _make_control_player(model="HomeView", companion_flags=None, setup_data=setup_data)
    assert player.airplay_discovery_info is not None
    player.airplay_discovery_info.decoded_properties.update(
        {
            "model": "HomeAccessory17,1",
            "features": "0x4A7FDE55,0x3C177BDE",
            "pi": HOMEVIEW_PI,
            "psi": HOMEVIEW_PSI,
        }
    )
    return player


def _monitoring_device() -> MagicMock:
    """Create a pyatv device that offers playback monitoring."""
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: (
        feature == FeatureName.PushUpdates
    )
    device.metadata.playing = AsyncMock(return_value=Playing(device_state=DeviceState.Idle))
    return device


def _tunnel_error(cause: Exception) -> pyatv_exceptions.ProtocolError:
    """Return the error pyatv raises when the remote control tunnel fails on a cause."""
    error = pyatv_exceptions.ProtocolError("Failed to set up remote control channel")
    error.__cause__ = cause
    return error


def test_a_homeview_takes_no_transient_mrp_and_offers_no_mrp_pairing() -> None:
    """A HomeView refuses the transient tunnel and shows no PIN for an MRP pairing."""
    homeview = _make_homeview()

    assert homeview._uses_transient_mrp is False
    assert homeview.mrp_pairing_supported is False
    homepod = _make_control_player(model="HomePod Mini", companion_flags="0x62792")
    assert homepod._uses_transient_mrp is True


async def test_a_homeview_monitors_playback_with_its_streaming_pairing() -> None:
    """Without MRP credentials the tunnel of a HomeView connects with its streaming pairing."""
    homeview = _make_homeview(setup_data={CONF_AIRPLAY_CREDENTIALS: STREAMING_CREDENTIALS})

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            return_value=_monitoring_device(),
        ) as connect,
        patch.object(homeview, "update_state"),
    ):
        assert await homeview._connect_mrp() is False

    assert homeview._mrp_device is not None
    assert connect.await_args is not None
    config = connect.await_args.args[0]
    service = config.get_service(Protocol.AirPlay)
    assert service is not None
    credentials = parse_credentials(service.credentials)
    assert credentials.type == AuthenticationType.HAP
    assert credentials.ltpk == bytes.fromhex("33" * 32)
    assert credentials.ltsk == bytes.fromhex("11" * 32)
    assert credentials.atv_id == HOMEVIEW_PSI.encode()
    assert credentials.client_id == DACP_ID.encode()
    # pyatv only opens the tunnel of a model it does not know when it is forced
    settings = await connect.await_args.kwargs["storage"].get_settings(config)
    assert settings.protocols.airplay.mrp_tunnel == MrpTunnel.Force


async def test_stored_mrp_credentials_of_a_homeview_win_over_its_streaming_pairing() -> None:
    """MRP credentials of a PIN pairing are used before the streaming pairing."""
    stored = "ltpk:ltsk:accessory-id:client-id"
    homeview = _make_homeview(
        setup_data={CONF_AIRPLAY_CREDENTIALS: STREAMING_CREDENTIALS, CONF_MRP_CREDENTIALS: stored}
    )

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            return_value=_monitoring_device(),
        ) as connect,
        patch.object(homeview, "update_state"),
    ):
        assert await homeview._connect_mrp() is False

    assert connect.await_args is not None
    service = connect.await_args.args[0].get_service(Protocol.AirPlay)
    assert service is not None
    assert service.credentials == stored


async def test_a_homeview_without_a_streaming_pairing_is_not_monitored() -> None:
    """A HomeView without a streaming pairing, or without an accessory id, is not connected."""
    unpaired = _make_homeview()
    without_id = _make_homeview(setup_data={CONF_AIRPLAY_CREDENTIALS: STREAMING_CREDENTIALS})
    assert without_id.airplay_discovery_info is not None
    del without_id.airplay_discovery_info.decoded_properties["pi"]
    del without_id.airplay_discovery_info.decoded_properties["psi"]

    for homeview in (unpaired, without_id):
        with patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
        ) as connect:
            assert await homeview._connect_mrp() is False
        connect.assert_not_awaited()


def test_a_homeview_without_psi_takes_pi_as_accessory_id() -> None:
    """The streaming pairing of a HomeView that advertises no `psi` is verified against `pi`."""
    homeview = _make_homeview(setup_data={CONF_AIRPLAY_CREDENTIALS: STREAMING_CREDENTIALS})
    assert homeview.airplay_discovery_info is not None
    del homeview.airplay_discovery_info.decoded_properties["psi"]

    credentials = parse_credentials(homeview._reused_mrp_credentials)

    assert credentials.atv_id == HOMEVIEW_PI.encode()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            pyatv_exceptions.InvalidCredentialsError("invalid or missing credentials"),
            "invalid or missing credentials",
        ),
        (
            _tunnel_error(pyatv_exceptions.AuthenticationError("incorrect device response")),
            "incorrect device response",
        ),
    ],
    ids=["rejected", "verify-failed"],
)
async def test_a_refused_streaming_pairing_is_kept_and_not_tried_again(
    error: Exception, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused streaming pairing warns once, stays for streaming and is not tried again."""
    setup_data: dict[str, object] = {CONF_AIRPLAY_CREDENTIALS: STREAMING_CREDENTIALS}
    homeview = _make_homeview(setup_data=setup_data)

    with (
        caplog.at_level(logging.WARNING),
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            side_effect=error,
        ) as connect,
    ):
        assert await homeview._connect_mrp() is False
        assert await homeview._connect_mrp() is False

    connect.assert_awaited_once()
    assert setup_data[CONF_AIRPLAY_CREDENTIALS] == STREAMING_CREDENTIALS
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "reuse the AirPlay pairing" in warnings[0].getMessage()
    assert reason in warnings[0].getMessage()

    # a new streaming pairing is tried again
    setup_data[CONF_AIRPLAY_CREDENTIALS] = "44" * 96
    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            return_value=_monitoring_device(),
        ) as connect,
        patch.object(homeview, "update_state"),
    ):
        assert await homeview._connect_mrp() is False
    connect.assert_awaited_once()


async def test_a_streaming_pairing_is_retried_after_a_connection_failure() -> None:
    """A tunnel that fails for another reason than the pairing is tried again with it."""
    homeview = _make_homeview(setup_data={CONF_AIRPLAY_CREDENTIALS: STREAMING_CREDENTIALS})

    with patch(
        "music_assistant.providers.airplay.control_player.pyatv.connect",
        side_effect=_tunnel_error(OSError("host unreachable")),
    ):
        assert await homeview._connect_mrp() is True

    assert homeview._reused_mrp_credentials is not None


def test_a_streaming_homeview_follows_its_reported_volume() -> None:
    """Stream volume and device volume are one control on a HomeView, as on a HomePod."""
    homeview = _make_homeview()
    homeview.stream = MagicMock(running=True)
    homeview._attr_volume_level = 62

    assert homeview._follows_stream_volume is True
    with patch.object(homeview, "update_state"):
        homeview._handle_volume_update("mrp", 30)

    assert homeview.volume_level == 30
    assert _make_control_player()._follows_stream_volume is False


def test_the_tunnel_of_a_homeview_is_no_power_control() -> None:
    """The MRP tunnel of a HomeView is not trusted with power commands, as on a HomePod."""
    homeview = _make_homeview()
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.TurnOn
    homeview._mrp_device = device

    assert PlayerFeature.POWER not in homeview.supported_features


def test_mrp_credentials_are_scoped_to_transport() -> None:
    """Native and tunneled MRP keep independent pairing credentials."""
    player = _make_control_player(
        setup_data={
            CONF_MRP_CREDENTIALS: "tunnel-creds",
            CONF_NATIVE_MRP_CREDENTIALS: "native-creds",
        }
    )
    assert player._mrp_credentials == "tunnel-creds"

    player.mrp_discovery_info = _service_info(
        MRP_DISCOVERY_TYPE,
        properties={"SystemBuildVersion": "18A123"},
    )

    assert player._mrp_credentials == "native-creds"


def test_protocol_config_uses_its_own_discovery_address() -> None:
    """MRP connects to the AirPlay endpoint rather than a Companion-only address."""
    player = _make_control_player()
    player.companion_discovery_info = _service_info(
        COMPANION_DISCOVERY_TYPE,
        address="192.168.1.10",
    )
    airplay_info = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        address="192.168.1.20",
    )

    config = player._build_config(
        airplay_info,
        Protocol.AirPlay,
        None,
        PairingRequirement.NotNeeded,
    )

    assert config is not None
    assert str(config.address) == "192.168.1.20"


@pytest.mark.parametrize(
    ("manufacturer", "model", "expected_type"),
    [
        ("Apple", "Apple TV 4K", AirPlayControlPlayer),
        ("Apple", "HomePod Mini", AirPlayControlPlayer),
        # Macs are multi-purpose devices, not standalone players.
        ("Apple", "MacBook Pro", GenericAirPlayPlayer),
        # Advertised control capabilities never promote a third-party receiver.
        ("Receiver", "Generic", GenericAirPlayPlayer),
    ],
)
async def test_provider_selects_player_model_from_device_identity(
    manufacturer: str,
    model: str,
    expected_type: type[AirPlayPlayer],
) -> None:
    """The player model follows the device identity, not discovered capabilities."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider.logger = logging.getLogger("test.airplay.provider")
    provider.config = MagicMock()
    provider.config.instance_id = "airplay"
    provider._bridge_manager = MagicMock()
    provider._bridge_manager.evaluate_bridge = AsyncMock()
    provider.dashboards = MagicMock()
    provider._companion_info_by_address = {
        "192.168.1.10": _service_info(
            COMPANION_DISCOVERY_TYPE,
            properties={"rpFl": "0x367A2"},
        )
    }
    provider._mrp_info_by_address = {}
    provider._pair_records = {}
    provider._pair_carriers = {}
    provider.mass.discovery.async_find_mdns_service = AsyncMock(return_value=None)
    provider.mass.players.register = AsyncMock()
    provider.mass.players.get_protocol.return_value = None
    provider.mass.players.wants_protocol.return_value = True
    provider.mass.config.get_protocol_value.side_effect = lambda _protocol_id, _key, default=None: (
        default
    )
    info = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        properties={"features": AP2_FEATURES},
    )

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_ip_addresses_from_zeroconf",
            return_value=["192.168.1.10"],
        ),
        patch(
            "music_assistant.providers.airplay.provider.get_model_info",
            return_value=(manufacturer, model),
        ),
    ):
        await provider._setup_player("player", "Player", info)

    player = provider.mass.players.register.await_args.args[0]
    assert isinstance(player, expected_type)


async def test_apple_device_setup_attaches_discovered_companion_service() -> None:
    """An Apple device picks up its Companion service discovered by name."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider.logger = logging.getLogger("test.airplay.provider")
    provider.config = MagicMock()
    provider.config.instance_id = "airplay"
    provider._bridge_manager = MagicMock()
    provider._bridge_manager.evaluate_bridge = AsyncMock()
    provider.dashboards = MagicMock()
    provider._companion_info_by_address = {}
    provider._mrp_info_by_address = {}
    provider._pair_records = {}
    provider._pair_carriers = {}
    companion_info = _service_info(
        COMPANION_DISCOVERY_TYPE,
        properties={"rpFl": "0x367A2"},
    )

    async def _find_service(
        service_type: str,
        display_name: str,
        timeout: float = 3.0,
    ) -> MagicMock | None:
        _ = display_name, timeout
        return companion_info if service_type == COMPANION_DISCOVERY_TYPE else None

    provider.mass.discovery.async_find_mdns_service = AsyncMock(side_effect=_find_service)
    provider.mass.players.register = AsyncMock()
    provider.mass.players.get_protocol.return_value = None
    provider.mass.players.wants_protocol.return_value = True
    provider.mass.config.get_protocol_value.side_effect = lambda _protocol_id, _key, default=None: (
        default
    )
    info = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        properties={"model": "AppleTV11,1"},
    )
    info.parsed_addresses.return_value = ["fd00::10", "192.168.1.10"]

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_ip_addresses_from_zeroconf",
            return_value=["fd00::10"],
        ),
        patch(
            "music_assistant.providers.airplay.provider.get_model_info",
            return_value=("Apple", "Apple TV 4K"),
        ),
    ):
        await provider._setup_player("apple", "Apple TV", info)

    player = provider.mass.players.register.await_args.args[0]
    assert isinstance(player, AirPlayControlPlayer)
    assert player.companion_discovery_info is companion_info


async def test_companion_discovery_is_attached_and_retained_during_sleep() -> None:
    """The last Companion endpoint remains available when mDNS withdraws it."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider._companion_info_by_address = {}
    player = _make_control_player(companion_flags=None)
    player.address = "fd00::10"
    assert player.airplay_discovery_info is not None
    cast("MagicMock", player.airplay_discovery_info).parsed_addresses.return_value = [
        "fd00::10",
        "192.168.1.10",
    ]
    set_companion_info = AsyncMock()
    player.set_companion_discovery_info = set_companion_info  # type: ignore[method-assign]
    provider.get_players = MagicMock(return_value=[player])  # type: ignore[method-assign]
    provider.mass.players.get_protocol.return_value = player
    info = _service_info(COMPANION_DISCOVERY_TYPE)

    await provider._handle_companion_service_state_change(
        info.name,
        ServiceStateChange.Added,
        info,
    )
    set_companion_info.assert_awaited_once_with(info)

    await provider._handle_companion_service_state_change(
        info.name,
        ServiceStateChange.Removed,
        None,
    )
    set_companion_info.assert_awaited_once_with(info)
    assert provider._companion_info_by_address["192.168.1.10"] is info


async def test_control_service_cache_prunes_addresses_no_longer_advertised() -> None:
    """A control service that moves to a new address leaves no stale cache entry."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider._companion_info_by_address = {}
    provider.get_players = MagicMock(return_value=[])  # type: ignore[method-assign]
    info = _service_info(COMPANION_DISCOVERY_TYPE)
    other_info = _service_info(COMPANION_DISCOVERY_TYPE, address="192.168.1.60")
    other_info.name = f"other.{COMPANION_DISCOVERY_TYPE}"
    moved_info = _service_info(COMPANION_DISCOVERY_TYPE, address="192.168.1.40")

    for service_info in (info, other_info, moved_info):
        await provider._handle_companion_service_state_change(
            service_info.name,
            ServiceStateChange.Updated,
            service_info,
        )

    assert "192.168.1.10" not in provider._companion_info_by_address
    assert provider._companion_info_by_address["192.168.1.40"] is moved_info
    assert provider._companion_info_by_address["192.168.1.60"] is other_info


async def test_mrp_discovery_is_attached_by_shared_address() -> None:
    """A native MRP service is attached to its controlled AirPlay endpoint."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider._mrp_info_by_address = {}
    provider._pair_records = {}
    provider._pair_carriers = {}
    player = _make_control_player(companion_flags=None)
    set_mrp_info = AsyncMock()
    player.set_mrp_discovery_info = set_mrp_info  # type: ignore[method-assign]
    provider.get_players = MagicMock(return_value=[player])  # type: ignore[method-assign]
    info = _service_info(MRP_DISCOVERY_TYPE)

    await provider._handle_mrp_service_state_change(
        info.name,
        ServiceStateChange.Added,
        info,
    )

    set_mrp_info.assert_awaited_once_with(info)
    assert provider._mrp_info_by_address["192.168.1.10"] is info


async def test_late_companion_discovery_never_changes_player_model() -> None:
    """A control service appearing for a generic endpoint never changes its model."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider.logger = logging.getLogger("test.airplay.provider")
    provider.config = MagicMock()
    provider.config.instance_id = "airplay"
    provider._companion_info_by_address = {}
    # a bare provider (built via __new__) lacks the bridge manager that
    # supported_features consults; a real one exists before any player does
    provider._bridge_manager = MagicMock(get_bridge=MagicMock(return_value=None))
    generic_player = GenericAirPlayPlayer(
        provider=provider,
        protocol_id=PLAYER_ID,
        raop_discovery_info=None,
        airplay_discovery_info=_service_info(AIRPLAY_DISCOVERY_TYPE),
        address="192.168.1.10",
        display_name="Controlled receiver",
        manufacturer="Receiver",
        model="Model",
    )
    provider.get_players = MagicMock(return_value=[generic_player])  # type: ignore[method-assign]
    provider.mass.players.unregister = AsyncMock()
    provider.mass.players.register = AsyncMock()
    info = _service_info(
        COMPANION_DISCOVERY_TYPE,
        properties={"rpFl": "0x367A2"},
    )

    await provider._handle_companion_service_state_change(
        info.name,
        ServiceStateChange.Added,
        info,
    )

    provider.mass.players.unregister.assert_not_awaited()
    provider.mass.players.register.assert_not_awaited()


async def test_generic_device_setup_skips_control_discovery() -> None:
    """A non-Apple receiver registers without Companion/MRP service lookups."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider.logger = logging.getLogger("test.airplay.provider")
    provider.config = MagicMock()
    provider.config.instance_id = "airplay"
    provider._bridge_manager = MagicMock()
    provider._bridge_manager.evaluate_bridge = AsyncMock()
    provider.dashboards = MagicMock()
    provider._companion_info_by_address = {}
    provider._mrp_info_by_address = {}
    provider._pair_records = {}
    provider._pair_carriers = {}
    provider.mass.discovery.async_find_mdns_service = AsyncMock(return_value=None)
    provider.mass.players.register = AsyncMock()
    provider.mass.players.get_protocol.return_value = None
    provider.mass.players.wants_protocol.return_value = True
    provider.mass.config.get_protocol_value.side_effect = lambda _protocol_id, _key, default=None: (
        default
    )
    info = _service_info(
        AIRPLAY_DISCOVERY_TYPE,
        properties={"model": "ThirdPartyReceiver1,1", "features": "0x0"},
    )

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_ip_addresses_from_zeroconf",
            return_value=["192.168.1.10"],
        ),
        patch(
            "music_assistant.providers.airplay.provider.get_model_info",
            return_value=("Receiver", "Generic"),
        ),
    ):
        await provider._setup_player("player", "Player", info)

    player = provider.mass.players.register.await_args.args[0]
    assert isinstance(player, GenericAirPlayPlayer)
    control_lookups = [
        lookup_call
        for lookup_call in provider.mass.discovery.async_find_mdns_service.await_args_list
        if lookup_call.args
        and lookup_call.args[0] in (COMPANION_DISCOVERY_TYPE, MRP_DISCOVERY_TYPE)
    ]
    assert not control_lookups


async def test_related_discovery_finds_differently_named_cached_service() -> None:
    """Control discovery can match a cached service by address instead of name."""
    provider = AirPlayProvider.__new__(AirPlayProvider)
    provider.mass = MagicMock()
    provider.mass.discovery.aiozc.zeroconf.cache.cache = {
        "_companion-link._tcp.local.": {},
        "uuid._companion-link._tcp.local.": {},
    }
    info = _service_info(COMPANION_DISCOVERY_TYPE)
    info.async_request = AsyncMock(return_value=True)

    with patch(
        "music_assistant.providers.airplay.provider.AsyncServiceInfo",
        return_value=info,
    ) as service_info:
        result = await provider._find_cached_discovery_info(
            COMPANION_DISCOVERY_TYPE,
            {"192.168.1.10"},
        )

    assert result is info
    service_info.assert_called_once_with(
        COMPANION_DISCOVERY_TYPE,
        "uuid._companion-link._tcp.local.",
    )


async def test_list_installed_app_ids_none_when_feature_unavailable() -> None:
    """No AppList feature available on the device returns None."""
    player = _make_control_player()
    with patch.object(player, "_device_for_feature", return_value=None):
        assert await player.async_list_installed_app_ids() is None


async def test_list_installed_app_ids_none_on_command_error() -> None:
    """A control-channel error while listing apps returns None."""
    player = _make_control_player()
    device = MagicMock()
    device.apps.app_list = AsyncMock(side_effect=pyatv_exceptions.CommandError("boom"))
    with patch.object(player, "_device_for_feature", return_value=device):
        assert await player.async_list_installed_app_ids() is None


async def test_list_installed_app_ids_returns_bundle_ids() -> None:
    """A successful app list returns the set of installed bundle ids."""
    player = _make_control_player()
    device = MagicMock()
    device.apps.app_list = AsyncMock(return_value=[App("App A", "com.a"), App("App B", "com.b")])
    with patch.object(player, "_device_for_feature", return_value=device):
        assert await player.async_list_installed_app_ids() == {"com.a", "com.b"}


async def test_launch_app_raises_when_feature_unavailable() -> None:
    """Launching with no LaunchApp feature raises PlayerCommandFailed."""
    player = _make_control_player()
    with (
        patch.object(player, "_device_for_feature", return_value=None),
        pytest.raises(PlayerCommandFailed),
    ):
        await player.async_launch_app("musicassistant://dashboard/show")


async def test_launch_app_wraps_command_error() -> None:
    """A control-channel error while launching raises PlayerCommandFailed."""
    player = _make_control_player()
    device = MagicMock()
    device.apps.launch_app = AsyncMock(side_effect=pyatv_exceptions.CommandError("nope"))
    with (
        patch.object(player, "_device_for_feature", return_value=device),
        pytest.raises(PlayerCommandFailed),
    ):
        await player.async_launch_app("musicassistant://dashboard/show")


async def test_launch_app_dispatches_to_device() -> None:
    """Launching on an available device dispatches the value over Companion."""
    player = _make_control_player()
    device = MagicMock()
    device.apps.launch_app = AsyncMock()
    with patch.object(player, "_device_for_feature", return_value=device):
        await player.async_launch_app("musicassistant://dashboard/show")
    device.apps.launch_app.assert_awaited_once_with("musicassistant://dashboard/show")


def _record_reconnect_waits(delays: list[float]) -> AbstractContextManager[object]:
    """Patch the reconnect wait to record its timeout and return without sleeping."""

    async def _wait_for(coro: Coroutine[object, object, object], timeout: float) -> None:
        coro.close()
        delays.append(timeout)
        raise TimeoutError

    return patch(
        "music_assistant.providers.airplay.control_player.asyncio.wait_for",
        side_effect=_wait_for,
    )


async def test_failing_control_connect_backs_off_to_a_cap() -> None:
    """A receiver that keeps refusing is retried with a doubling delay, capped at 10 min."""
    player = _make_control_player()
    delays: list[float] = []
    connect = AsyncMock(side_effect=[True] * 7 + [False])

    with (
        patch.object(player, "_connect_control_services", connect),
        _record_reconnect_waits(delays),
    ):
        await player._connection_loop()

    assert delays == [30, 60, 120, 240, 480, 600, 600]


async def test_channel_drop_during_successful_pass_is_retried() -> None:
    """A channel that drops while the other one is still connecting gets reconnected."""
    player = _make_control_player()
    calls = 0

    async def _connect() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            player._schedule_connection()
        return False

    with patch.object(player, "_connect_control_services", side_effect=_connect):
        player._connection_task = asyncio.create_task(player._connection_loop())
        await asyncio.wait_for(player._connection_task, 1)

    assert calls == 2


async def test_forced_control_reconnect_resets_backoff() -> None:
    """A forced reconnect (new mDNS record, config or pairing) starts at the initial delay."""
    player = _make_control_player()
    delays: list[float] = []
    # the cancellation stands in for the forced reconnect aborting the running loop
    connect = AsyncMock(side_effect=[True, True, True, asyncio.CancelledError(), True, False])

    with (
        patch.object(player, "_connect_control_services", connect),
        _record_reconnect_waits(delays),
    ):
        with pytest.raises(asyncio.CancelledError):
            await player._connection_loop()
        player._schedule_connection(force=True)
        await player._connection_loop()

    assert delays == [30, 60, 120, 30]


async def test_dropped_control_channel_wakes_backoff_wait() -> None:
    """A live channel that drops reconnects without waiting out another channel's backoff."""
    player = _make_control_player()
    waiting = asyncio.Event()
    calls = 0

    async def _connect() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            waiting.set()
            return True
        return False

    with patch.object(player, "_connect_control_services", side_effect=_connect):
        task = asyncio.create_task(player._connection_loop())
        player._connection_task = task
        await waiting.wait()
        await asyncio.sleep(0)
        player._schedule_connection()
        await asyncio.wait_for(task, 1)

    assert calls == 2
    # waking the loop keeps the failing channel's backoff
    assert player._reconnect_delay == 60


async def test_a_detach_ends_the_reconnect_backoff() -> None:
    """A detach ends a loop that waits out its backoff, and a later channel drop starts none."""
    player = _make_control_player()
    waiting = asyncio.Event()

    async def _connect() -> bool:
        waiting.set()
        return True

    with (
        patch.object(player, "_connect_control_services", side_effect=_connect),
        patch.object(player, "_disconnect_control_services", AsyncMock()),
    ):
        task = asyncio.create_task(player._connection_loop())
        player._connection_task = task
        await waiting.wait()
        await asyncio.sleep(0)
        create_task = cast("MagicMock", player.mass.create_task)
        create_task.reset_mock()

        await player.on_detach()
        player._schedule_connection()

    assert task.done()
    create_task.assert_not_called()
    assert not player._reconnect_wakeup.is_set()


async def test_an_attach_after_a_detach_connects_the_control_services_again() -> None:
    """The same object attached again after a detach connects its control services again."""
    player = _make_control_player()
    cast("MagicMock", player.provider).bridge_manager.evaluate_bridge = AsyncMock()
    cast("MagicMock", player.mass.create_task).side_effect = lambda coro, **_: asyncio.create_task(
        coro
    )
    connect = AsyncMock(return_value=False)

    async def _bind() -> None:
        await player.on_config_updated()
        await player.on_attach(MagicMock())
        assert player._connection_task is not None
        await asyncio.wait_for(player._connection_task, 1)

    with (
        patch.object(player, "_connect_control_services", connect),
        patch.object(player, "_disconnect_control_services", AsyncMock()),
    ):
        await _bind()
        connect.assert_awaited_once()
        await player.on_detach()
        connect.reset_mock()

        await _bind()

    connect.assert_awaited_once()


def _make_set_player(
    *, homepods_only: bool = False, config_values: dict[str, object] | None = None
) -> tuple[AirPlayControlPlayer, MagicMock]:
    """
    Create an Apple TV that carries a home theater set, and the speaker of that set.

    :param homepods_only: The stored value of the option to play on the HomePods only.
    :param config_values: The settings of the set.
    """
    player = _make_control_player(
        setup_data={CONF_COMPANION_CREDENTIALS: "credentials"}, config_values=config_values
    )
    cast("MagicMock", player.airplay_discovery_info).decoded_properties.update(
        {"psgid": "3F2A9C1E", "psgsz": "2", "psgtp": "1", "pgmid": "0", "gpn": "Study"}
    )
    cast("MagicMock", player.mass.config).get_protocol_value.side_effect = (
        lambda _protocol_id, key, default=None: (
            homepods_only if key == CONF_HOMEPODS_ONLY else default
        )
    )
    speaker = _make_speaker("192.168.1.61")
    cast("MagicMock", player.provider).get_set_speakers.return_value = [speaker]
    return player, speaker


def _make_speaker(address: str) -> MagicMock:
    """
    Create a HomePod of a home theater set.

    :param address: The address of the HomePod.
    """
    speaker = MagicMock(
        stream=None,
        address=address,
        display_name=f"HomePod {address}",
        protocol_id=f"ap{address}",
        volume_echo_pending=False,
        airplay_discovery_info=_service_info(
            AIRPLAY_DISCOVERY_TYPE,
            properties={"features": AP2_FEATURES, "model": "AudioAccessory6,1"},
            address=address,
        ),
    )
    speaker.name = f"HomePod {address}"
    return speaker


def _speaker_device(player: AirPlayControlPlayer) -> MagicMock:
    """
    Give a set a connection to its speaker that sets its volume, and return it.

    :param player: The Apple TV that carries the set.
    """
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.SetVolume
    device.audio.set_volume = AsyncMock()
    player._speaker = player.speakers[0]
    player._speaker_device = device
    return device


@pytest.mark.parametrize("command", ["play", "play_media"])
@pytest.mark.parametrize("homepods_only", [False, True])
async def test_a_set_wakes_its_apple_tv_unless_it_plays_on_its_homepods_only(
    command: str, homepods_only: bool
) -> None:
    """
    A set has the power control and the wake of its Apple TV, which play leaves out.

    With the HomePods only there is no session to wake the Apple TV for, and no power
    control the players controller could switch it on with before playback.
    """
    player, speaker = _make_set_player(homepods_only=homepods_only)
    player._attr_powered = False
    # resume reaches the stream of the set, which plays on its speaker
    speaker.stream = MagicMock(running=True, session=MagicMock())

    assert (PlayerFeature.POWER in player.supported_features) is not homepods_only
    with (
        patch.object(AirPlayControlPlayer, "_wake_for_playback", AsyncMock()) as wake,
        patch.object(AirPlayPlayer, command, AsyncMock()) as base_command,
    ):
        if command == "play":
            await player.play()
        else:
            await player.play_media(MagicMock())

    assert wake.await_count == (0 if homepods_only else 1)
    base_command.assert_awaited_once()


async def test_a_bridged_set_on_its_homepods_only_stops_through_the_bridge() -> None:
    """A stop reaches the Sendspin bridge that feeds the speakers, not the Apple TV's remote."""
    player, speaker = _make_set_player(homepods_only=True)
    speaker.stream = MagicMock(running=True, session=None)
    bridge_manager = cast("MagicMock", player.provider).bridge_manager
    bridge_manager.stop_streaming.return_value = True

    with patch.object(player, "_device_for_feature", return_value=None) as remote:
        await player.stop()

    bridge_manager.stop_streaming.assert_called_once_with(player.protocol_id)
    remote.assert_not_called()


async def test_the_volume_of_a_set_is_not_the_volume_of_its_apple_tv() -> None:
    """The set's volume never goes to the Apple TV, nor does the Apple TV's volume come back."""
    player, _ = _make_set_player()
    device = MagicMock()
    device.audio.set_volume = AsyncMock()

    with patch.object(player, "_device_for_feature", return_value=device):
        await player.volume_set(30)
        await player.volume_mute(True)
    player._handle_volume_update("companion", 70)

    device.audio.set_volume.assert_not_awaited()
    assert player.volume_level == 30
    assert player.volume_muted is True


@pytest.mark.parametrize("muted", [False, True], ids=["audible", "muted"])
@pytest.mark.parametrize("streaming", [False, True], ids=["idle", "streaming"])
def test_a_set_follows_the_volume_of_its_speakers(streaming: bool, muted: bool) -> None:
    """A level a speaker of the set reports is taken over, never sent back."""
    player, speaker = _make_set_player()
    speaker.stream = MagicMock(running=streaming)
    device = _speaker_device(player)
    # Companion owns the volume of the Apple TV, not the one of the speakers
    player._companion_device = MagicMock(spec=AppleTV)
    player._attr_volume_level = 62
    player._attr_volume_muted = muted

    with patch.object(player, "update_state"):
        player._handle_volume_update("speaker", 30)

    assert player.volume_level == 30
    assert player.volume_muted is False
    cast("MagicMock", player.mass.config).set_protocol_value.assert_called_once_with(
        PLAYER_ID, CONF_STORED_VOLUME, 30
    )
    cast("MagicMock", player.provider).bridge_manager.sync_volume.assert_called_with(PLAYER_ID)
    speaker.stream.send_cli_command.assert_not_called()
    device.audio.set_volume.assert_not_called()


def test_a_set_ignores_the_echo_of_its_own_volume_while_it_streams() -> None:
    """A level echoed back within the window of any speaker that was sent one does not win."""
    player, speaker = _make_set_player()
    other = _make_speaker("192.168.1.62")
    cast("MagicMock", player.provider).get_set_speakers.return_value = [speaker, other]
    speaker.stream = MagicMock(running=True)
    player._attr_volume_level = 62

    other.volume_echo_pending = True
    player._handle_volume_update("speaker", 30)
    assert player.volume_level == 62

    other.volume_echo_pending = False
    with patch.object(player, "update_state"):
        player._handle_volume_update("speaker", 30)
    assert player.volume_level == 30


def test_the_volume_reports_of_a_set_can_be_ignored_while_it_streams() -> None:
    """The setting to ignore the volume reports of a device covers the speakers of a set."""
    player, speaker = _make_set_player(config_values={CONF_IGNORE_VOLUME: True})
    speaker.stream = MagicMock(running=True)
    player._attr_volume_level = 62

    player._handle_volume_update("speaker", 30)

    assert player.volume_level == 62


@pytest.mark.parametrize("muted", [False, True], ids=["audible", "muted"])
@pytest.mark.parametrize("streaming", [False, True], ids=["idle", "streaming"])
def test_a_zero_a_speaker_of_a_set_reports_changes_nothing(streaming: bool, muted: bool) -> None:
    """A 0 a speaker reports leaves the level and the mute of the set alone."""
    player, speaker = _make_set_player()
    speaker.stream = MagicMock(running=streaming)
    player._attr_volume_level = 62
    player._attr_volume_muted = muted

    with patch.object(player, "update_state") as update_state:
        player._handle_volume_update("speaker", 0)

    assert player.volume_level == 62
    assert player.volume_muted is muted
    update_state.assert_not_called()


def test_a_device_without_a_set_ignores_the_volume_of_a_former_speaker() -> None:
    """A report over a connection to a speaker of a set that is gone changes nothing."""
    player = _make_control_player()
    player._attr_volume_level = 62

    player._handle_volume_update("speaker", 30)

    assert player.volume_level == 62


@pytest.mark.parametrize("streaming", [False, True], ids=["idle", "streaming"])
async def test_the_volume_set_on_a_set_reaches_its_speakers(streaming: bool) -> None:
    """A volume reaches the speakers over their streams, or over the connection while idle."""
    player, speaker = _make_set_player()
    speaker.stream = MagicMock(running=streaming, send_cli_command=AsyncMock())
    device = _speaker_device(player)

    with patch.object(player, "update_state"):
        await player.volume_set(30)

    assert player.volume_level == 30
    if streaming:
        speaker.stream.send_cli_command.assert_awaited_once_with("VOLUME=30")
        device.audio.set_volume.assert_not_awaited()
    else:
        speaker.stream.send_cli_command.assert_not_awaited()
        device.audio.set_volume.assert_awaited_once_with(30)


async def test_an_idle_set_is_muted_on_its_speakers() -> None:
    """Muting an idle set sets its speakers to 0, unmuting restores their level."""
    player, _ = _make_set_player()
    device = _speaker_device(player)
    player._attr_volume_level = 42
    muted: list[bool | None] = []

    with patch.object(player, "update_state"):
        for mute in (True, False):
            await player.volume_mute(mute)
            muted.append(player.volume_muted)

    assert muted == [True, False]
    assert [call.args for call in device.audio.set_volume.await_args_list] == [(0,), (42,)]
    assert player.volume_level == 42


async def test_unmuting_an_idle_set_restores_the_level_set_while_it_was_muted() -> None:
    """A level set on a muted set while it streams is the one an unmute afterwards restores."""
    player, speaker = _make_set_player()
    device = _speaker_device(player)
    player._attr_volume_level = 42

    with patch.object(player, "update_state"):
        await player.volume_mute(True)
        speaker.stream = MagicMock(running=True, send_cli_command=AsyncMock())
        await player.volume_set(30)
        speaker.stream = None
        await player.volume_mute(False)

    assert device.audio.set_volume.await_args.args == (30,)
    assert player.volume_level == 30


async def test_a_set_connects_to_one_of_its_speakers() -> None:
    """A set connects to its first speaker that answers, without any credentials."""
    player, first = _make_set_player()
    second = _make_speaker("192.168.1.62")
    cast("MagicMock", player.provider).get_set_speakers.return_value = [first, second]
    device = MagicMock(spec=AppleTV)
    device.features.in_state.return_value = False

    with patch(
        "music_assistant.providers.airplay.control_player.pyatv.connect",
        side_effect=[OSError("no route"), device],
    ) as connect:
        assert await player._connect_speaker() is False
        # one connection is enough
        assert await player._connect_speaker() is False

    configs = [call.args[0] for call in connect.await_args_list]
    assert [str(config.address) for config in configs] == [first.address, second.address]
    service = configs[1].get_service(Protocol.AirPlay)
    assert service is not None
    assert service.credentials is None
    assert service.identifier == second.protocol_id
    storage = connect.await_args_list[1].kwargs["storage"]
    settings = await storage.get_settings(configs[1])
    assert settings.protocols.airplay.mrp_tunnel == MrpTunnel.Force
    assert player._speaker_device is device
    assert device.audio.listener is player._speaker_listener
    # pyatv only keeps a weak reference to its listeners
    assert player._speaker_listener is not None


@pytest.mark.parametrize(("reported", "expected"), [(30, 30), (0, 62)])
async def test_a_set_takes_over_the_level_known_at_connect(reported: int, expected: int) -> None:
    """A level known at connect is taken over; a HomePod that reported none yet shows 0."""
    player, _ = _make_set_player()
    player._attr_volume_level = 62
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.Volume
    device.audio.volume = reported

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect", return_value=device
        ),
        patch.object(player, "update_state"),
    ):
        await player._connect_speaker()

    assert player.volume_level == expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [(0.05, 5), (TimeoutError(), 30), (KeyError("request"), 30)],
    ids=["answered", "no answer", "connection closed"],
)
async def test_a_set_asks_its_speaker_for_the_level_at_connect(
    answer: float | Exception, expected: int
) -> None:
    """The level a HomePod answers at connect is taken over; without an answer, pyatv's is."""
    player, _ = _make_set_player()
    player._attr_volume_level = 62
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: feature == FeatureName.Volume
    device.audio, protocol = _mrp_audio(answer, known_level=30.0)

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect", return_value=device
        ),
        patch.object(player, "update_state"),
    ):
        await player._connect_speaker()

    request = protocol.send_and_receive.await_args.args[0]
    assert request.type == protobuf.GET_VOLUME_MESSAGE
    assert protobuf.extract_inner(request).outputDeviceUID == "homepod-uid"
    assert player.volume_level == expected


@pytest.mark.parametrize("set_remains", [True, False], ids=["other speaker", "no set"])
async def test_a_set_lets_go_of_a_speaker_that_left_it(set_remains: bool) -> None:
    """The connection to a HomePod that left the set moves to one that is in it, if any."""
    player, _ = _make_set_player()
    old_device = _speaker_device(player)
    other = _make_speaker("192.168.1.62")
    provider = cast("MagicMock", player.provider)
    if set_remains:
        provider.get_set_speakers.return_value = [other]
    else:
        assert player.airplay_discovery_info is not None
        del player.airplay_discovery_info.decoded_properties["psgid"]
    new_device = MagicMock(spec=AppleTV)
    new_device.features.in_state.return_value = False

    with patch(
        "music_assistant.providers.airplay.control_player.pyatv.connect", return_value=new_device
    ):
        assert await player._connect_speaker() is False

    old_device.close.assert_called_once()
    assert player._speaker is (other if set_remains else None)
    assert player._speaker_device is (new_device if set_remains else None)


async def test_a_set_retries_until_one_of_its_speakers_answers() -> None:
    """A speaker that does not answer is given up on after a while and tried again later."""
    player, _ = _make_set_player()

    async def _never(*_args: object, **_kwargs: object) -> None:
        await asyncio.Event().wait()

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect", side_effect=_never
        ) as connect,
        patch("music_assistant.providers.airplay.control_player._SPEAKER_CONNECT_TIMEOUT", 0.01),
    ):
        assert await asyncio.wait_for(player._connect_speaker(), 1) is True

    connect.assert_awaited_once()
    assert player._speaker_device is None


async def test_only_a_set_with_speakers_connects_to_one() -> None:
    """Neither a plain Apple TV nor a set that has no speaker yet opens a connection."""
    plain = _make_control_player()
    empty, _ = _make_set_player()
    cast("MagicMock", empty.provider).get_set_speakers.return_value = []

    with patch("music_assistant.providers.airplay.control_player.pyatv.connect") as connect:
        assert await plain._connect_speaker() is False
        assert await empty._connect_speaker() is False

    connect.assert_not_called()


async def test_a_lost_connection_to_a_speaker_moves_to_another_one() -> None:
    """A HomePod that drops out is replaced; what plays on the Apple TV itself is left alone."""
    player, first = _make_set_player()
    second = _make_speaker("192.168.1.62")
    cast("MagicMock", player.provider).get_set_speakers.return_value = [first, second]
    cast("MagicMock", player.mass.create_task).side_effect = lambda coro, **_: asyncio.create_task(
        coro
    )
    device = _speaker_device(player)
    mrp_device = MagicMock(spec=AppleTV)
    player._mrp_device = mrp_device
    other_device = MagicMock(spec=AppleTV)
    other_device.features.in_state.return_value = False

    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect",
            side_effect=[OSError("no route"), other_device],
        ),
        patch.object(player, "_connect_companion", AsyncMock(return_value=False)),
        patch.object(player, "_clear_external_state") as clear,
    ):
        player._handle_connection_closed("speaker", device)
        # pyatv reports the close of the device it lost as well
        player._handle_connection_closed("speaker", device)
        assert player._connection_task is not None
        await asyncio.wait_for(player._connection_task, 1)

    device.close.assert_called_once()
    clear.assert_not_called()
    assert player._speaker is second
    assert player._speaker_device is other_device
    assert player._mrp_device is mrp_device


async def test_a_reconnect_of_the_apple_tv_leaves_the_connection_to_its_speaker() -> None:
    """A changed record of the Apple TV does not touch the connection to a HomePod of its set."""
    player, _ = _make_set_player()
    device = _speaker_device(player)
    player._restart_connections = True

    with (
        patch("music_assistant.providers.airplay.control_player.pyatv.connect") as connect,
        patch.object(player, "_connect_companion", AsyncMock(return_value=False)),
        patch.object(player, "_connect_mrp", AsyncMock(return_value=False)),
    ):
        assert await player._connect_control_services() is False

    connect.assert_not_called()
    device.close.assert_not_called()
    assert player._speaker_device is device


def test_a_new_speaker_gives_its_set_a_connection() -> None:
    """A set that has no connection yet connects when its speakers change."""
    player, _ = _make_set_player()

    with patch.object(player, "_schedule_connection") as schedule:
        # not attached yet: the attach itself connects
        player.on_speakers_changed()
        schedule.assert_not_called()

        player.set_player(MagicMock())
        player.on_speakers_changed()
        schedule.assert_called_once_with()

        _speaker_device(player)
        player.on_speakers_changed()
        schedule.assert_called_once_with()

        # the connected one left the set
        cast("MagicMock", player.provider).get_set_speakers.return_value = []
        player.on_speakers_changed()
        assert schedule.call_count == 2


async def test_a_detached_set_closes_its_connection_before_its_speakers_are_released() -> None:
    """The HomePods of a disabled set become players of their own without a second connection."""
    player, _ = _make_set_player()
    device = _speaker_device(player)
    cast("MagicMock", player.mass.players).wants_protocol.return_value = False
    closed_before_release: list[bool] = []

    def _release(_set_id: str) -> None:
        closed_before_release.append(device.close.called)

    cast("MagicMock", player.provider).release_set_speakers = MagicMock(side_effect=_release)

    await player.on_detach()

    assert closed_before_release == [True]


def _playing_speaker_device(*features: FeatureName) -> MagicMock:
    """
    Create a connection to a HomePod that reports what an iPhone plays to its set.

    :param features: The features the HomePod offers next to its playback updates.
    """
    device = MagicMock(spec=AppleTV)
    device.features.in_state.side_effect = lambda _state, feature: (
        feature in {FeatureName.PushUpdates, *features}
    )
    device.metadata.app = App("Music", "com.apple.Music")
    device.metadata.playing = AsyncMock(
        return_value=Playing(device_state=DeviceState.Playing, title="Track")
    )
    return device


async def _connect_playing_speaker(player: AirPlayControlPlayer, device: MagicMock) -> None:
    """
    Connect a set whose Apple TV is not paired to its playing HomePod.

    :param player: The Apple TV that carries the set.
    :param device: The connection to the HomePod.
    """
    with (
        patch(
            "music_assistant.providers.airplay.control_player.pyatv.connect", return_value=device
        ),
        patch.object(player, "_connect_companion", AsyncMock(return_value=False)),
        patch.object(player, "update_state"),
    ):
        assert await player._connect_control_services() is False


def _report_playback(player: AirPlayControlPlayer, playing: Playing) -> PlaybackState:
    """
    Push a playback update over the connection of a set to its HomePod.

    :param player: The Apple TV that carries the set.
    :param playing: The playback the HomePod reports.
    """
    listener = player._speaker_push_listener
    assert listener is not None
    with patch.object(player, "update_state"):
        listener.playstatus_update(MagicMock(), playing)
    return player.playback_state


async def test_a_set_follows_what_another_sender_plays_to_its_speakers() -> None:
    """What an iPhone plays to a set shows on the set without a pairing of its Apple TV."""
    player, _ = _make_set_player(homepods_only=True)
    device = _playing_speaker_device()

    await _connect_playing_speaker(player, device)

    device.push_updater.start.assert_called_once_with()
    # pyatv only keeps a weak reference to its listeners
    assert device.push_updater.listener is player._speaker_push_listener
    assert player.playback_state == PlaybackState.PLAYING
    assert player.active_source == "com.apple.Music"
    assert player.current_media is not None
    assert player.current_media.title == "Track"

    # a HomePod can report playback without any metadata
    playing = Playing(device_state=DeviceState.Playing)
    assert _report_playback(player, playing) == PlaybackState.PLAYING
    assert player.current_media.title == "Music"

    device.metadata.app = None
    idle = Playing(device_state=DeviceState.Idle)
    assert _report_playback(player, idle) == PlaybackState.IDLE
    assert player.active_source is None


async def test_a_streaming_set_ignores_the_playback_its_speaker_reports() -> None:
    """The stream of Music Assistant is what a HomePod reports while the set plays it."""
    player, speaker = _make_set_player()
    speaker.stream = MagicMock(running=True)

    await _connect_playing_speaker(player, _playing_speaker_device())

    assert player.active_source is None
    assert player.current_media is None


@pytest.mark.parametrize(
    ("command", "feature"),
    [
        ("play", FeatureName.Play),
        ("pause", FeatureName.Pause),
        ("stop", FeatureName.Stop),
        ("next_track", FeatureName.Next),
        ("previous_track", FeatureName.Previous),
    ],
)
async def test_the_controls_of_a_set_reach_the_speaker_whose_playback_shows(
    command: str, feature: FeatureName
) -> None:
    """The controls act on what the HomePods play, not on an app of their Apple TV."""
    player, _ = _make_set_player(homepods_only=True)
    # pyatv offers Home on every MRP connection, which stops nothing on a HomePod
    device = _playing_speaker_device(feature, FeatureName.Home)
    remote = device.remote_control = MagicMock()
    remote_command = command.removesuffix("_track")
    setattr(remote, remote_command, AsyncMock())
    companion = MagicMock(spec=AppleTV)
    companion.features.in_state.return_value = True
    player._companion_device = companion
    await _connect_playing_speaker(player, device)

    await getattr(player, command)()

    getattr(remote, remote_command).assert_awaited_once_with()
    remote.home.assert_not_called()
    assert not companion.remote_control.mock_calls


async def test_an_idle_set_keeps_the_controls_of_its_apple_tv() -> None:
    """While nothing plays on the HomePods, the controls act on the Apple TV as before."""
    player, _ = _make_set_player()
    device = _playing_speaker_device(FeatureName.Play)
    device.metadata.playing.return_value = Playing(device_state=DeviceState.Idle)
    companion = MagicMock(spec=AppleTV)
    companion.features.in_state.return_value = True
    player._companion_device = companion

    await _connect_playing_speaker(player, device)

    assert player._device_for_feature(FeatureName.Play) is companion


async def test_a_monitored_apple_tv_wins_over_the_speaker_of_its_set() -> None:
    """Playback is read from one device: the Apple TV itself while that is monitored."""
    player, _ = _make_set_player()
    speaker_device = _playing_speaker_device()
    await _connect_playing_speaker(player, speaker_device)
    assert player.active_source == "com.apple.Music"
    cast("MagicMock", player.airplay_discovery_info).decoded_properties["model"] = "AppleTV11,1"
    cast("dict[str, object]", player.config.setup_data)[CONF_MRP_CREDENTIALS] = "credentials"
    apple_tv = _playing_speaker_device()
    # the app the HomePods played is open on the Apple TV, where it plays nothing
    apple_tv.metadata.playing.return_value = Playing(device_state=DeviceState.Idle)

    with (
        patch.object(player, "_build_config", return_value=MagicMock()),
        patch.object(player, "_mrp_tunnel_storage", AsyncMock()),
        patch.object(player, "_pyatv_connect", AsyncMock(return_value=apple_tv)),
        patch.object(player, "update_state"),
    ):
        assert await player._connect_mrp() is False

    assert player._mrp_device is apple_tv
    playing = Playing(device_state=DeviceState.Playing)
    assert _report_playback(player, playing) == PlaybackState.IDLE

    # an Apple TV that does not answer anymore leaves it to the speaker again
    with (
        patch.object(player, "_connect_companion", AsyncMock(return_value=False)),
        patch.object(player, "_connect_mrp", AsyncMock(return_value=True)),
        patch.object(player, "_schedule_connection"),
        patch.object(player, "update_state"),
    ):
        player._handle_connection_closed("mrp", apple_tv)
        assert await player._connect_control_services() is True

    assert player._speaker_device is speaker_device
    assert player.active_source == "com.apple.Music"


@pytest.mark.parametrize("ending", ["connection lost", "updates failed", "left the set"])
async def test_a_set_drops_the_playback_of_a_speaker_it_lost(ending: str) -> None:
    """What a HomePod reported last does not stay on the set when its connection ends."""
    player, _ = _make_set_player(homepods_only=True)
    device = _playing_speaker_device()
    await _connect_playing_speaker(player, device)

    with (
        patch.object(player, "update_state"),
        patch.object(player, "_schedule_connection") as schedule,
    ):
        if ending == "connection lost":
            player._handle_connection_closed("speaker", device)
        elif ending == "updates failed":
            device.push_updater.listener.playstatus_error(device.push_updater, OSError("gone"))
        else:
            cast("MagicMock", player.provider).get_set_speakers.return_value = []
            await player._connect_speaker()

    assert schedule.called is (ending != "left the set")
    device.close.assert_called_once_with()
    assert player._speaker_device is None
    assert player.playback_state == PlaybackState.IDLE
    assert player.active_source is None
    assert player.current_media is None


async def test_the_speakers_of_a_set_play_on_while_its_apple_tv_sleeps() -> None:
    """An Apple TV that goes to sleep does not end what plays on the HomePods."""
    player, _ = _make_set_player()
    await _connect_playing_speaker(player, _playing_speaker_device())

    with patch.object(player, "update_state"):
        player._handle_power_update("companion", PowerState.Off)

    assert player.powered is False
    assert player.playback_state == PlaybackState.PLAYING
    assert player.active_source == "com.apple.Music"


async def test_the_artwork_of_a_set_comes_from_the_speaker_whose_playback_shows() -> None:
    """The artwork of what another sender plays is read from the HomePod that reports it."""
    player, _ = _make_set_player(homepods_only=True)
    device = _playing_speaker_device(FeatureName.Artwork)
    device.metadata.artwork_id = "cover"
    device.metadata.artwork = AsyncMock(
        return_value=ArtworkInfo(b"artwork-bytes", "image/jpeg", 512, 512)
    )
    await _connect_playing_speaker(player, device)

    assert await player.async_get_external_artwork("cover") == b"artwork-bytes"


async def test_the_volume_of_an_idle_pair_is_the_native_volume_of_its_homepod() -> None:
    """
    The HomePod that carries a stereo pair is a speaker of it: its native volume is the pair's.

    As for a HomePod of its own, a volume goes to the device and one it reports comes back.
    """
    player = _make_control_player()
    cast("MagicMock", player.airplay_discovery_info).decoded_properties.update(
        {"tsid": "7C1E5A20", "gid": "7C1E5A20+0+AABBCC003301", "gpn": "Loft"}
    )
    cast("MagicMock", player.provider).get_pair_position.return_value = 0
    cast("MagicMock", player.provider).get_set_speakers.return_value = [MagicMock(stream=None)]
    assert player.carries_set is True
    device = MagicMock()
    device.audio.set_volume = AsyncMock()

    with patch.object(player, "_device_for_feature", return_value=device):
        await player.volume_set(30)
    player._handle_volume_update("companion", 45)

    device.audio.set_volume.assert_awaited_once_with(30)
    assert player.volume_level == 45


def test_the_state_of_a_set_follows_its_speakers_while_they_play() -> None:
    """While its speaker streams, the Apple TV going to standby or playing an app is ignored."""
    player, speaker = _make_set_player()
    speaker.stream = MagicMock(running=True, session=MagicMock())
    player._attr_powered = True
    player._attr_playback_state = PlaybackState.PLAYING
    media = MagicMock()
    player._attr_current_media = media

    with patch.object(player, "update_state"):
        player._handle_power_update("companion", PowerState.Off)
        player._handle_playing_update(
            Playing(device_state=DeviceState.Playing, title="An app on the TV")
        )

    assert player.playback_state == PlaybackState.PLAYING
    assert player.current_media is media
    # as for a plain Apple TV, a sleep reported while Music Assistant streams is ignored
    assert player.powered is True


@pytest.mark.parametrize("command", ["play", "play_media"])
async def test_a_set_whose_apple_tv_does_not_wake_fails_to_play_as_a_plain_apple_tv(
    command: str,
) -> None:
    """A wake for playback that fails raises for a set just as for a plain Apple TV."""
    room, speaker = _make_set_player()
    plain = _make_control_player(setup_data={CONF_COMPANION_CREDENTIALS: "credentials"})
    speaker.stream = MagicMock(running=True, session=MagicMock())
    device = MagicMock()
    device.power.turn_on = AsyncMock(side_effect=pyatv_exceptions.CommandError("no answer"))
    for apple_tv in (room, plain):
        apple_tv._attr_powered = False

    with (
        patch.object(AirPlayControlPlayer, "_device_for_power_feature", return_value=device),
        patch.object(AirPlayPlayer, "play", AsyncMock()),
        patch.object(AirPlayPlayer, "play_media", AsyncMock()),
        patch.object(AirPlayControlPlayer, "_stream_active", True),
    ):
        args = (MagicMock(),) if command == "play_media" else ()
        for apple_tv in (room, plain):
            with pytest.raises(PlayerCommandFailed, match="no answer"):
                await getattr(apple_tv, command)(*args)
        # and so do its power and a wake asked for itself, such as for a dashboard
        with pytest.raises(PlayerCommandFailed, match="no answer"):
            await room.power(True)
        with pytest.raises(PlayerCommandFailed, match="no answer"):
            await room.wake()
