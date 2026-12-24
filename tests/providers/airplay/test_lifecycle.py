"""Tests for the lifecycle of AirPlay devices on a running server: discovery, loss, removal."""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import (
    ChannelLayout,
    FlowStepType,
    IdentifierType,
    PlayerType,
    ProtocolRole,
)
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceInfo

from music_assistant.controllers.players.protocol_linking import PLAYER_ID_PREFIX
from music_assistant.providers.airplay.constants import (
    AIRPLAY_DISCOVERY_TYPE,
    CONF_AIRPLAY_CREDENTIALS,
    CONF_HOMEPODS_ONLY,
    CONF_STORED_VOLUME,
    RAOP_DISCOVERY_TYPE,
)
from music_assistant.providers.airplay.control_player import AirPlayControlPlayer
from music_assistant.providers.airplay.helpers import ReceiverInfo
from music_assistant.providers.airplay.player import AirPlayPlayer, GenericAirPlayPlayer
from music_assistant.providers.airplay.provider import AirPlayProvider
from music_assistant.providers.airplay.stream import AirPlayStream
from tests.scenarios.harness import Scenario

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from music_assistant.models.player import Player

DEVICE_ID = "00:11:22:33:44:55"
PROTOCOL_ID = "ap001122334455"
ADDRESS = "192.168.1.50"
MEMBER_MAC = "00:11:22:33:44:66"
RAOP_NAME = f"001122334455@Receiver A.{RAOP_DISCOVERY_TYPE}"


def _service(
    name: str = "Receiver A",
    device_id: str = DEVICE_ID,
    address: str = ADDRESS,
    *,
    manufacturer: str = "Acme",
    model: str = "Receiver1,1",
    flags: str = "0x4",
) -> AsyncServiceInfo:
    """Return the _airplay._tcp record a receiver advertises."""
    return AsyncServiceInfo(
        AIRPLAY_DISCOVERY_TYPE,
        f"{name}.{AIRPLAY_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton(address)],
        port=7000,
        properties={
            "deviceid": device_id,
            "manufacturer": manufacturer,
            "model": model,
            "features": "0x4A7FDFD5,0x3C177FDE",
            "flags": flags,
        },
    )


async def _announce(
    scenario: Scenario,
    provider: AirPlayProvider,
    info: AsyncServiceInfo,
    state_change: ServiceStateChange = ServiceStateChange.Added,
) -> AirPlayPlayer | None:
    """Hand an mDNS record to the provider as discovery does; return its protocol object."""
    await provider.on_mdns_service_state_change(info.name, state_change, info)
    await scenario.settle()
    device_id = str(info.decoded_properties["deviceid"])
    protocol_id = f"ap{device_id.replace(':', '').lower()}"
    return provider.get_player(protocol_id)


async def _lines(*lines: str) -> AsyncGenerator[str]:
    """Yield the stderr lines of a cliairplay process."""
    for line in lines:
        yield line


def _player_of(protocol: AirPlayPlayer | None) -> Player:
    """Return the player a protocol is attached to."""
    assert protocol is not None
    assert protocol.player is not None
    return protocol.player


async def test_a_new_receiver_is_an_audio_protocol_of_a_minted_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A receiver first seen now gets a player of its own, its AirPlay id as identifier."""
    protocol = await _announce(scenario, provider, _service())

    assert isinstance(protocol, GenericAirPlayPlayer)
    assert protocol.role == ProtocolRole.AUDIO
    player = _player_of(protocol)
    assert player.player_id.startswith(PLAYER_ID_PREFIX)
    assert player.player_id != PROTOCOL_ID
    assert player.available is True
    assert (IdentifierType.AIRPLAY_ID, PROTOCOL_ID) in protocol.identifiers
    assert (IdentifierType.MAC_ADDRESS, DEVICE_ID) in protocol.identifiers


async def test_the_stored_volume_comes_back_with_the_receiver(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """The volume is stored on the protocol record and survives the device going away."""
    protocol = await _announce(scenario, provider, _service())
    player_id = _player_of(protocol).player_id
    assert protocol is not None

    await protocol.volume_set(33)

    config = scenario.mass.config
    assert config.get_protocol_value(PROTOCOL_ID, CONF_STORED_VOLUME) == 33
    assert config.get_player_value(player_id, CONF_STORED_VOLUME) is None

    await _announce(scenario, provider, _service(), ServiceStateChange.Removed)
    assert provider.get_player(PROTOCOL_ID) is None
    lost = scenario.player(player_id)
    assert lost is not None
    assert lost.available is False

    back = await _announce(scenario, provider, _service())

    assert back is not None
    assert back is not protocol
    assert back.volume_level == 33
    assert _player_of(back).player_id == player_id
    assert _player_of(back).available is True


async def test_an_attached_receiver_is_left_alone_by_a_repeated_record(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Discovery replays the records it holds; an attached receiver is not attached again."""
    protocol = await _announce(scenario, provider, _service())

    with patch.object(
        scenario.mass.players, "register", wraps=scenario.mass.players.register
    ) as spy:
        again = await _announce(scenario, provider, _service(name="Receiver A2"))

    spy.assert_not_called()
    assert again is protocol
    assert protocol is not None
    assert protocol.name == "Receiver A2"


async def test_a_mac_is_no_player_until_enabled(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A Mac is disabled by default: listed in the settings, a player once the user enables it."""
    mac = _service(name="Office Mac", manufacturer="Apple Inc.", model="MacBookPro18,3")

    assert await _announce(scenario, provider, mac) is None
    listed = [
        config for config in await scenario.player_configs() if config.default_name == "Office Mac"
    ]
    assert [config.enabled for config in listed] == [False]
    # nothing is set up for the device, and discovery offering it again does not attach it
    bridge_manager = provider.bridge_manager
    assert isinstance(bridge_manager, MagicMock)
    bridge_manager.evaluate_bridge.assert_not_awaited()
    with patch.object(
        scenario.mass.players, "register", wraps=scenario.mass.players.register
    ) as spy:
        assert await _announce(scenario, provider, mac) is None
    spy.assert_not_called()
    assert scenario.visible_players() == []

    await scenario.enable(listed[0].player_id)
    protocol = await _announce(scenario, provider, mac)

    assert _player_of(protocol).player_id == listed[0].player_id
    assert _player_of(protocol).available is True


async def test_a_removed_player_forgets_its_bridge_and_comes_back_as_a_new_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Removal reaches the protocol; a receiver still on the network returns with a new id."""
    protocol = await _announce(scenario, provider, _service())
    player_id = _player_of(protocol).player_id

    await scenario.remove(player_id)

    bridge_manager = provider.bridge_manager
    assert isinstance(bridge_manager, MagicMock)
    bridge_manager.remove_bridge.assert_awaited_with(PROTOCOL_ID, permanent=True)
    assert scenario.player(player_id) is None
    assert provider.get_player(PROTOCOL_ID) is None

    back = await _announce(scenario, provider, _service())

    assert _player_of(back).player_id not in (player_id, PROTOCOL_ID)


async def test_a_receiver_that_still_answers_keeps_its_player_when_its_record_runs_out(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A RAOP record that ran out without a goodbye is no removal while the device answers."""
    protocol = await _announce(scenario, provider, _service())
    player_id = _player_of(protocol).player_id
    confirm = AsyncMock(return_value=True)

    with patch.object(scenario.mass.discovery, "async_confirm_mdns_service", confirm):
        await provider.on_mdns_service_state_change(RAOP_NAME, ServiceStateChange.Removed, None)
    await scenario.settle()

    confirm.assert_awaited_once_with(RAOP_DISCOVERY_TYPE, RAOP_NAME, ADDRESS)
    assert provider.get_player(PROTOCOL_ID) is protocol
    player = scenario.player(player_id)
    assert player is not None
    assert player.available is True
    bridge_manager = provider.bridge_manager
    assert isinstance(bridge_manager, MagicMock)
    bridge_manager.remove_bridge.assert_not_awaited()
    assert isinstance(provider.dashboards, MagicMock)
    provider.dashboards.unregister.assert_not_called()


async def test_a_receiver_that_does_not_answer_is_unregistered_when_its_record_goes(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A removed RAOP record of a device that does not answer when asked takes its player away."""
    protocol = await _announce(scenario, provider, _service())
    player_id = _player_of(protocol).player_id

    await provider.on_mdns_service_state_change(RAOP_NAME, ServiceStateChange.Removed, None)
    await scenario.settle()

    confirm = scenario.mass.discovery.async_confirm_mdns_service
    assert isinstance(confirm, AsyncMock)
    confirm.assert_awaited_once_with(RAOP_DISCOVERY_TYPE, RAOP_NAME, ADDRESS)
    assert provider.get_player(PROTOCOL_ID) is None
    player = scenario.player(player_id)
    assert player is not None
    assert player.available is False
    bridge_manager = provider.bridge_manager
    assert isinstance(bridge_manager, MagicMock)
    bridge_manager.remove_bridge.assert_awaited_once_with(PROTOCOL_ID)
    assert isinstance(provider.dashboards, MagicMock)
    provider.dashboards.unregister.assert_called_once_with(PROTOCOL_ID)


async def test_two_receivers_on_one_host_stay_two_players(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    Two AirPlay receivers on one host stay two players.

    Software receivers advertise a locally administered device id, so both resolve to
    the hardware MAC address of their host, which they then share.
    """
    scenario.arp[ADDRESS] = "00:11:22:33:44:01"
    first = await _announce(scenario, provider, _service("Zone A", "0A:11:22:33:44:0A"))
    second = await _announce(scenario, provider, _service("Zone B", "0A:11:22:33:44:0B"))

    assert first is not None
    assert second is not None
    assert (IdentifierType.MAC_ADDRESS, "00:11:22:33:44:01") in first.identifiers
    assert (IdentifierType.MAC_ADDRESS, "00:11:22:33:44:01") in second.identifiers
    assert _player_of(first) is not _player_of(second)


async def test_a_receiver_with_a_new_random_id_at_every_start_stays_one_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A receiver that makes up its device id at every start comes back to its own player.

    The AirPlay app of an Android TV does so: the ids it advertises are random, some of
    them look like a hardware MAC address, and none is the id it had before.
    """
    scenario.arp[ADDRESS] = "48:7E:48:47:2D:2E"
    tv = "Android TV"
    first = await _announce(scenario, provider, _service(tv, "E5:A2:0E:0E:40:6C"))
    player_id = _player_of(first).player_id
    await _announce(
        scenario, provider, _service(tv, "E5:A2:0E:0E:40:6C"), ServiceStateChange.Removed
    )

    second = await _announce(scenario, provider, _service(tv, "DB:29:BF:A2:0D:EB"))
    assert _player_of(second).player_id == player_id
    await _announce(
        scenario, provider, _service(tv, "DB:29:BF:A2:0D:EB"), ServiceStateChange.Removed
    )
    third = await _announce(scenario, provider, _service(tv, "10:BA:7C:1B:92:8C"))

    assert _player_of(third).player_id == player_id
    assert [config.player_id for config in await scenario.player_configs()] == [player_id]
    config = scenario.mass.config
    assert config.get_protocol_record("ape5a20e0e406c") is None
    assert config.get_protocol_record("apdb29bfa20deb") is None
    assert config.get_protocol_ids_of_player(player_id) == ["ap10ba7c1b928c"]


async def test_a_receiver_that_restarts_under_a_new_random_id_without_a_goodbye_stays_one_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A receiver that restarts under a new random id before its old records expire keeps its player.

    The old id sends no goodbye, so it still looks online. Its _airplay._tcp record name now
    carries the new id from the same address: the old id holds that name no longer.
    """
    scenario.arp[ADDRESS] = "48:7E:48:47:2D:2E"
    tv = "Android TV"
    first = await _announce(scenario, provider, _service(tv, "41:CE:CA:1A:5C:58"))
    player_id = _player_of(first).player_id

    second = await _announce(scenario, provider, _service(tv, "50:FA:BC:5B:D2:CC"))

    assert _player_of(second).player_id == player_id
    assert provider.get_player("ap41ceca1a5c58") is None
    assert [config.player_id for config in await scenario.player_configs()] == [player_id]
    assert scenario.mass.config.get_protocol_ids_of_player(player_id) == ["ap50fabc5bd2cc"]


async def test_a_receiver_of_the_same_name_on_another_host_leaves_the_first_one_alone(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A record of the same name from another address takes no receiver offline."""
    first = await _announce(scenario, provider, _service("Speaker", "11:22:33:44:55:66"))
    player_id = _player_of(first).player_id
    await _announce(scenario, provider, _service("Speaker", "66:55:44:33:22:11", "192.168.1.99"))

    assert provider.get_player("ap112233445566") is first
    assert _player_of(first).player_id == player_id


async def test_a_receiver_with_a_new_random_id_and_address_at_every_start_stays_one_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A receiver that comes back under a new random id and address is found by its hardware MAC.

    Most of its random ids look like a hardware MAC address, so only an ARP lookup of its
    new address finds the MAC it had.
    """
    tv = "Android TV"
    starts = (
        ("77:CC:F0:48:F2:36", "192.168.1.34"),
        ("98:A2:44:43:9A:F4", "192.168.1.35"),
        ("10:BA:7C:1B:92:8C", "192.168.1.36"),
    )
    player_id = None
    for device_id, address in starts:
        scenario.arp[address] = "48:7E:48:47:2D:2E"
        protocol = await _announce(scenario, provider, _service(tv, device_id, address))
        player_id = player_id or _player_of(protocol).player_id
        assert _player_of(protocol).player_id == player_id
        await _announce(
            scenario, provider, _service(tv, device_id, address), ServiceStateChange.Removed
        )

    assert player_id is not None
    assert [config.player_id for config in await scenario.player_configs()] == [player_id]
    assert scenario.mass.config.get_protocol_ids_of_player(player_id) == ["ap10ba7c1b928c"]


async def test_a_receiver_with_a_new_random_id_comes_back_to_a_player_from_before_2_11(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    The id a player from before the protocols kept their own identifiers stored is no veto.

    Such a player keeps the identifiers of its device on the player, the AirPlay id of the
    receiver included, which would otherwise rule out every new id the receiver makes up.
    """
    tv = "Android TV"
    scenario.arp["192.168.1.34"] = "48:7E:48:47:2D:2E"
    first = await _announce(scenario, provider, _service(tv, "77:CC:F0:48:F2:36", "192.168.1.34"))
    player_id = _player_of(first).player_id
    await _announce(
        scenario,
        provider,
        _service(tv, "77:CC:F0:48:F2:36", "192.168.1.34"),
        ServiceStateChange.Removed,
    )
    scenario.mass.config.set(
        f"players/{player_id}/values/device_identifiers",
        {
            "mac_address": "77:CC:F0:48:F2:36",
            "ip_address": "192.168.1.34",
            "airplay_id": "ap77ccf048f236",
        },
    )

    scenario.arp["192.168.1.35"] = "48:7E:48:47:2D:2E"
    for device_id in ("98:A2:44:43:9A:F4", "E4:35:A5:59:2F:2F"):
        protocol = await _announce(scenario, provider, _service(tv, device_id, "192.168.1.35"))
        assert _player_of(protocol).player_id == player_id
        await _announce(
            scenario, provider, _service(tv, device_id, "192.168.1.35"), ServiceStateChange.Removed
        )

    assert [config.player_id for config in await scenario.player_configs()] == [player_id]


async def test_a_receiver_with_a_new_random_id_comes_back_past_the_output_riding_on_it(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    An output that rides on the protocol a receiver had is no veto when it comes back.

    The Sendspin bridge of an AirPlay receiver stores the AirPlay id it rides on.
    """
    tv = "Android TV"
    scenario.arp[ADDRESS] = "48:7E:48:47:2D:2E"
    first = await _announce(scenario, provider, _service(tv, "77:CC:F0:48:F2:36"))
    player_id = _player_of(first).player_id
    scenario.mass.config.set(
        "player_protocols/spb_77ccf048f236",
        {
            "protocol_id": "spb_77ccf048f236",
            "provider": "sendspin",
            "player_id": player_id,
            "role": "audio",
            "enabled": True,
            "default_name": f"{tv} (AirPlay)",
            "values": {
                "identifiers": [["airplay_id", "ap77ccf048f236"]],
                "underlying_player_id": "ap77ccf048f236",
            },
        },
    )
    # as a restart restores it: the stored output belongs to the player
    _player_of(first).protocol_ids.add("spb_77ccf048f236")
    await _announce(
        scenario, provider, _service(tv, "77:CC:F0:48:F2:36"), ServiceStateChange.Removed
    )

    second = await _announce(scenario, provider, _service(tv, "41:CE:CA:1A:5C:58"))

    assert _player_of(second).player_id == player_id


async def test_a_new_receiver_of_another_name_on_the_host_of_one_that_is_away_is_new(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Only a receiver with the name of the one that is away takes its place."""
    scenario.arp[ADDRESS] = "00:11:22:33:44:01"
    first = await _announce(scenario, provider, _service("Zone A", "0A:11:22:33:44:0A"))
    player_id = _player_of(first).player_id
    await _announce(
        scenario, provider, _service("Zone A", "0A:11:22:33:44:0A"), ServiceStateChange.Removed
    )

    other = await _announce(scenario, provider, _service("Zone B", "0A:11:22:33:44:0B"))

    assert _player_of(other).player_id != player_id
    assert scenario.mass.config.get_protocol_record("ap0a112233440a") is not None


async def test_a_receiver_of_the_same_name_with_another_hardware_mac_on_the_old_address_is_new(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    Two receivers with one factory name are two players, also when one gets the other's address.

    The network hands the address of a receiver that is away to another device; where both
    have a hardware MAC from ARP, those tell them apart.
    """
    scenario.arp[ADDRESS] = "00:11:22:33:44:01"
    first = await _announce(scenario, provider, _service("Speaker", "0A:11:22:33:44:0A"))
    player_id = _player_of(first).player_id
    await _announce(
        scenario, provider, _service("Speaker", "0A:11:22:33:44:0A"), ServiceStateChange.Removed
    )

    scenario.arp[ADDRESS] = "00:11:22:33:44:02"
    other = await _announce(scenario, provider, _service("Speaker", "0A:11:22:33:44:0B"))

    assert _player_of(other).player_id != player_id
    assert scenario.mass.config.get_protocol_record("ap0a112233440a") is not None


async def test_a_speaker_of_the_same_name_whose_id_is_its_hardware_mac_on_the_old_address_is_new(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    Two speakers with one factory name are two players when one gets the other's address.

    Most speakers advertise their hardware MAC as their id, which ARP confirms: two of
    those that differ are two devices, whatever address the network gave them.
    """
    scenario.arp[ADDRESS] = "00:11:22:33:44:0A"
    first = await _announce(scenario, provider, _service("Speaker", "00:11:22:33:44:0A"))
    player_id = _player_of(first).player_id
    await _announce(
        scenario, provider, _service("Speaker", "00:11:22:33:44:0A"), ServiceStateChange.Removed
    )

    scenario.arp[ADDRESS] = "00:11:22:33:44:0B"
    other = await _announce(scenario, provider, _service("Speaker", "00:11:22:33:44:0B"))

    assert _player_of(other).player_id != player_id


async def test_a_receiver_with_a_new_random_id_comes_back_by_its_address_when_arp_fails(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A receiver back under a new random id that ARP can not resolve is found by its address."""
    scenario.arp[ADDRESS] = "48:7E:48:47:2D:2E"
    tv = "Android TV"
    first = await _announce(scenario, provider, _service(tv, "41:CE:CA:1A:5C:58"))
    player_id = _player_of(first).player_id
    await _announce(
        scenario, provider, _service(tv, "41:CE:CA:1A:5C:58"), ServiceStateChange.Removed
    )

    del scenario.arp[ADDRESS]
    second = await _announce(scenario, provider, _service(tv, "50:FA:BC:5B:D2:CC"))

    assert _player_of(second).player_id == player_id


async def test_a_receiver_whose_record_holds_a_random_id_as_its_mac_comes_back_by_its_address(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A record from before ARP found the MAC of its receiver holds no hardware MAC.

    It stored the random id the receiver reported, which looks globally administered: the
    receiver that comes back under a new id with a MAC from ARP is found by its address.
    """
    tv = "Android TV"
    first = await _announce(scenario, provider, _service(tv, "41:CE:CA:1A:5C:58"))
    player_id = _player_of(first).player_id
    await _announce(
        scenario, provider, _service(tv, "41:CE:CA:1A:5C:58"), ServiceStateChange.Removed
    )

    scenario.arp[ADDRESS] = "48:7E:48:47:2D:2E"
    second = await _announce(scenario, provider, _service(tv, "50:FA:BC:5B:D2:CC"))

    assert _player_of(second).player_id == player_id


async def test_a_rejected_password_is_published_to_clients(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """The setup requirement a rejected password brings reaches the player state."""
    protocol = await _announce(scenario, provider, _service(flags="0x80"))
    assert protocol is not None
    player_id = _player_of(protocol).player_id
    protocol._store_device_password("wrong")
    protocol.update_state()
    await scenario.settle()
    before = scenario.player(player_id)
    assert before is not None
    assert before.needs_setup is False

    protocol.set_password_invalid(True)
    await scenario.settle()

    after = scenario.player(player_id)
    assert after is not None
    assert after.needs_setup is True
    assert after.setup_reason == "password_required"
    assert after.available is False


async def test_a_member_whose_stream_dies_leaves_the_airplay_group_for_its_own_protocol(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A device that falls out of an AirPlay group gets its volume on its own protocol again."""
    native = (await scenario.add_provider("sonos")).protocol(
        "RINCON_M", "Speaker M", identifiers={IdentifierType.MAC_ADDRESS: MEMBER_MAC}
    )
    await scenario.register(native)
    member_airplay = await _announce(
        scenario, provider, _service("Speaker M", MEMBER_MAC, "192.168.1.51")
    )
    leader = _player_of(await _announce(scenario, provider, _service()))
    member = _player_of(member_airplay)
    assert member_airplay is not None
    assert member.own_protocol is native
    await scenario.mass.players.cmd_set_members(
        leader.player_id, player_ids_to_add=[member.player_id]
    )
    await scenario.settle()
    assert member.player_id in leader.group_members
    assert member.active_output_protocol == member_airplay.protocol_id

    scenario.expect_log("cliairplay process stopped unexpectedly")
    stream = AirPlayStream(member_airplay)
    member_airplay.stream = stream
    stream._cli_proc = MagicMock(iter_stderr=MagicMock(return_value=_lines("final log line")))
    with (
        patch.object(member_airplay, "schedule_group_rejoin"),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await stream._stderr_reader()
        await scenario.idle()

    assert member.player_id not in leader.group_members
    assert member.synced_to is None
    assert member.active_output_protocol in (None, "native")
    native.commands.clear()
    await scenario.mass.players.cmd_volume_set(member.player_id, 25)
    assert ("volume_set", 25) in native.commands


async def test_an_apple_device_taken_off_its_player_connects_its_controls_again(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """The control protocol of an Apple device reconnects its services on its new player."""
    connect = AsyncMock(return_value=False)
    with patch.object(AirPlayControlPlayer, "_connect_control_services", connect):
        protocol = await _announce(
            scenario, provider, _service("Apple TV", manufacturer="Apple", model="Apple TV 4K")
        )
        cast_receiver = (await scenario.add_provider("chromecast")).protocol(
            "cast_tv", "Apple TV", role="audio", identifiers={IdentifierType.MAC_ADDRESS: DEVICE_ID}
        )
        await scenario.register(cast_receiver)
        assert isinstance(protocol, AirPlayControlPlayer)
        old_player_id = _player_of(protocol).player_id
        assert scenario.player_of(cast_receiver) == old_player_id
        connect.assert_awaited()
        connect.reset_mock()

        new_player_id = await scenario.mass.players.unlink_protocol(PROTOCOL_ID)
        await scenario.idle()

        assert _player_of(protocol).player_id == new_player_id != old_player_id
        connect.assert_awaited()


# Devices that answer for the host name of the receiver as well (ids and addresses made up).
OTHER_DEVICE_ID = "00:11:22:33:44:99"
OTHER_ADDRESS = "192.168.1.11"
SECOND_OTHER_DEVICE_ID = "00:11:22:33:44:98"
NEW_ADDRESS = "192.168.1.52"
THIRD_ADDRESS = "192.168.1.53"
PROBE = "music_assistant.providers.airplay.player.probe_receiver_info"
ALAC_44100_24 = 1 << 19
ALAC_48000_24 = 1 << 21


def _resolving_to(*addresses: str) -> AsyncServiceInfo:
    """Return the record of the receiver, its host name resolving to the addresses, newest first."""
    info = _service()
    info.addresses = [socket.inet_aton(address) for address in addresses]
    return info


def _probe(
    answers: dict[str, ReceiverInfo], held: dict[str, asyncio.Event] | None = None
) -> AsyncMock:
    """
    Return an /info probe that gets the given answer at each address.

    :param answers: What the device at each address says about itself.
    :param held: Addresses whose answer waits for an event.
    """

    async def probe(_mass: object, host: str, _port: int) -> ReceiverInfo:
        if held and host in held:
            await held[host].wait()
        return answers[host]

    return AsyncMock(side_effect=probe)


@pytest.mark.parametrize(
    ("answer", "expected_address"),
    [
        (ReceiverInfo(OTHER_DEVICE_ID, ALAC_48000_24), ADDRESS),
        (ReceiverInfo(DEVICE_ID), NEW_ADDRESS),
        # a refused request (as Apple devices answer) or no answer at all
        (ReceiverInfo(), NEW_ADDRESS),
        (ReceiverInfo(audio_formats=ALAC_48000_24), NEW_ADDRESS),
    ],
    ids=["another device", "the device itself", "refused or no answer", "no device id"],
)
async def test_a_new_address_is_taken_unless_another_device_answers_there(
    scenario: Scenario,
    provider: AirPlayProvider,
    answer: ReceiverInfo,
    expected_address: str,
) -> None:
    """A record with a new address moves the player there, unless another device answers."""
    protocol = await _announce(scenario, provider, _service())

    with patch(PROBE, _probe({NEW_ADDRESS: answer})) as probe:
        await _announce(scenario, provider, _resolving_to(NEW_ADDRESS))

    assert protocol is not None
    assert protocol.address == expected_address
    assert (IdentifierType.IP_ADDRESS, expected_address) in protocol.identifiers
    probe.assert_awaited_once_with(scenario.mass, NEW_ADDRESS, 7000)


async def test_the_first_address_where_the_device_answers_as_itself_is_taken(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Another device on the preferred address of a record is passed over for the next one."""
    protocol = await _announce(scenario, provider, _service())
    answers = {
        OTHER_ADDRESS: ReceiverInfo(OTHER_DEVICE_ID),
        NEW_ADDRESS: ReceiverInfo(DEVICE_ID),
    }

    with patch(PROBE, _probe(answers)):
        await _announce(scenario, provider, _resolving_to(OTHER_ADDRESS, NEW_ADDRESS))

    assert protocol is not None
    assert protocol.address == NEW_ADDRESS


async def test_the_address_is_kept_when_another_device_answers_at_every_new_one(
    scenario: Scenario, provider: AirPlayProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """The player stays where it is and says which devices answer at the addresses it skipped."""
    protocol = await _announce(scenario, provider, _service())
    caplog.set_level(logging.DEBUG, logger=provider.logger.name)
    answers = {
        NEW_ADDRESS: ReceiverInfo(OTHER_DEVICE_ID),
        OTHER_ADDRESS: ReceiverInfo(SECOND_OTHER_DEVICE_ID),
    }

    with patch(PROBE, _probe(answers)):
        await _announce(scenario, provider, _resolving_to(NEW_ADDRESS, OTHER_ADDRESS))

    assert protocol is not None
    assert protocol.address == ADDRESS
    assert [message for message in caplog.messages if message.startswith("Not using")] == [
        f"Not using {NEW_ADDRESS} for {protocol.display_name}: "
        f"another device answers there ({OTHER_DEVICE_ID})",
        f"Not using {OTHER_ADDRESS} for {protocol.display_name}: "
        f"another device answers there ({SECOND_OTHER_DEVICE_ID})",
    ]


async def test_a_record_back_on_the_current_address_stops_a_pending_check(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A check for an earlier record never moves the player once a record names its address."""
    protocol = await _announce(scenario, provider, _service())
    answered = asyncio.Event()
    # the new address would be taken: the device there does not say who it is
    answers = {NEW_ADDRESS: ReceiverInfo(), ADDRESS: ReceiverInfo(DEVICE_ID)}

    with patch(PROBE, _probe(answers, held={NEW_ADDRESS: answered})):
        await _announce(scenario, provider, _resolving_to(NEW_ADDRESS, ADDRESS))
        await _announce(scenario, provider, _resolving_to(ADDRESS, NEW_ADDRESS))
        answered.set()
        await scenario.settle()

    assert protocol is not None
    assert protocol.address == ADDRESS


async def test_the_latest_record_decides_the_address(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A newer record with another address replaces the check of the record before it."""
    protocol = await _announce(scenario, provider, _service())
    answered = asyncio.Event()
    answers = {NEW_ADDRESS: ReceiverInfo(), THIRD_ADDRESS: ReceiverInfo(DEVICE_ID)}

    with patch(PROBE, _probe(answers, held={NEW_ADDRESS: answered})):
        await _announce(scenario, provider, _resolving_to(NEW_ADDRESS))
        await _announce(scenario, provider, _resolving_to(THIRD_ADDRESS))
        answered.set()
        await scenario.settle()

    assert protocol is not None
    assert protocol.address == THIRD_ADDRESS


async def test_a_new_receiver_moves_to_where_it_answers_as_itself_and_learns_its_formats(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A new player is registered on the preferred address without waiting for an answer.

    It then moves to the first address where its own device answers, and takes the audio
    formats from that answer, not from the one of the other device.
    """
    answered = asyncio.Event()
    answers = {
        OTHER_ADDRESS: ReceiverInfo(OTHER_DEVICE_ID, ALAC_48000_24),
        ADDRESS: ReceiverInfo(DEVICE_ID, ALAC_44100_24),
    }

    with patch(PROBE, _probe(answers, held={OTHER_ADDRESS: answered})):
        protocol = await _announce(scenario, provider, _resolving_to(OTHER_ADDRESS, ADDRESS))
        assert protocol is not None
        assert protocol.address == OTHER_ADDRESS
        answered.set()
        await scenario.settle()

    assert protocol.address == ADDRESS
    assert protocol.advertised_audio_formats == ALAC_44100_24


async def test_a_new_receiver_takes_no_formats_from_another_device(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Where only another device answers, the new player keeps its address and learns nothing."""
    with patch(PROBE, _probe({OTHER_ADDRESS: ReceiverInfo(OTHER_DEVICE_ID, ALAC_48000_24)})):
        protocol = await _announce(scenario, provider, _resolving_to(OTHER_ADDRESS))

    assert protocol is not None
    assert protocol.address == OTHER_ADDRESS
    assert protocol.advertised_audio_formats == 0


async def test_a_record_that_confirms_the_address_does_not_stop_the_check_of_a_new_receiver(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """The other record of the device, arriving during the check of a new player, keeps it."""
    answered = asyncio.Event()
    answers = {
        OTHER_ADDRESS: ReceiverInfo(OTHER_DEVICE_ID, ALAC_48000_24),
        ADDRESS: ReceiverInfo(DEVICE_ID, ALAC_44100_24),
    }

    with patch(PROBE, _probe(answers, held={OTHER_ADDRESS: answered})):
        protocol = await _announce(scenario, provider, _resolving_to(OTHER_ADDRESS, ADDRESS))
        await _announce(scenario, provider, _resolving_to(OTHER_ADDRESS, ADDRESS))
        answered.set()
        await scenario.settle()

    assert protocol is not None
    assert protocol.address == ADDRESS
    assert protocol.advertised_audio_formats == ALAC_44100_24


# A home theater set: an Apple TV with a HomePod (or a stereo pair of them) as its speakers,
# with the TXT keys tvOS 27 advertises for it (ids, names and addresses made up).
SET_ID = "3F2A9C1E-7B44-4D0E-9A61-2C8D5E7F1A30"
APPLE_TV_ID = "AA:BB:CC:00:11:01"
APPLE_TV_PROTOCOL_ID = "apaabbcc001101"
HOMEPOD_ID = "AA:BB:CC:00:11:02"
HOMEPOD_PROTOCOL_ID = "apaabbcc001102"
SECOND_HOMEPOD_ID = "AA:BB:CC:00:11:03"
SECOND_HOMEPOD_PROTOCOL_ID = "apaabbcc001103"


def _set_device(
    name: str,
    device_id: str,
    address: str,
    position: int | None,
    *,
    model: str,
    flags: str,
    size: int = 2,
    set_id: str = SET_ID,
) -> AsyncServiceInfo:
    """
    Return the _airplay._tcp record of a device of a home theater set.

    :param position: Place in the set (0 for the Apple TV), None for a device outside a set.
    """
    properties = {
        "deviceid": device_id,
        "model": model,
        "features": "0x4A7FDFD5,0x3C177FDE",
        "flags": flags,
        "gid": set_id,
        "srcvers": "1005.13.2",
    }
    if position is not None:
        properties |= {
            "gpn": "Study",
            "psgid": set_id,
            "psgsz": str(size),
            "psgtp": "1",
            "pgm": "3",
            "pgmid": str(position),
        }
    return AsyncServiceInfo(
        AIRPLAY_DISCOVERY_TYPE,
        f"{name}.{AIRPLAY_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton(address)],
        port=7000,
        properties=properties,
    )


def _apple_tv(*, size: int = 2, set_id: str = SET_ID) -> AsyncServiceInfo:
    """Return the record of the Apple TV that carries the set (it advertises legacy pairing)."""
    return _set_device(
        "Apple TV Study",
        APPLE_TV_ID,
        "192.168.1.60",
        0,
        model="AppleTV14,1",
        flags="0x644",
        size=size,
        set_id=set_id,
    )


def _homepod(
    position: int | None = 1,
    *,
    device_id: str = HOMEPOD_ID,
    address: str = "192.168.1.61",
    size: int = 2,
) -> AsyncServiceInfo:
    """Return the record of a HomePod, a speaker of the set unless position is None."""
    return _set_device(
        f"HomePod {device_id[-2:]}",
        device_id,
        address,
        position,
        model="AudioAccessory11,1",
        flags="0xa0c04",
        size=size,
    )


def _homepod_raop(device_id: str = HOMEPOD_ID) -> AsyncServiceInfo:
    """Return the _raop._tcp record of a HomePod, which names no set."""
    raw_id = device_id.replace(":", "")
    return AsyncServiceInfo(
        RAOP_DISCOVERY_TYPE,
        f"{raw_id}@HomePod.{RAOP_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton("192.168.1.61")],
        port=7000,
        properties={"am": "AudioAccessory11,1", "ft": "0x4A7FDFD5,0x3C177FDE", "sf": "0xa0c04"},
    )


async def _homepod_gone(provider: AirPlayProvider, device_id: str = HOMEPOD_ID) -> None:
    """Hand the provider the goodbye of a HomePod's RAOP record."""
    await provider.on_mdns_service_state_change(
        _homepod_raop(device_id).name, ServiceStateChange.Removed, None
    )


@pytest.fixture
def apple_controls() -> Iterator[AsyncMock]:
    """Keep the control channels of the Apple devices off the network."""
    with patch.object(
        AirPlayControlPlayer, "_connect_control_services", AsyncMock(return_value=False)
    ) as connect:
        yield connect


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("apple_tv_first", [True, False])
async def test_an_apple_tv_and_its_homepod_are_one_player_named_after_the_room(
    scenario: Scenario, provider: AirPlayProvider, apple_tv_first: bool
) -> None:
    """Whichever record comes first, the HomePod is a speaker of the Apple TV, no player."""
    records = [_apple_tv(), _homepod()] if apple_tv_first else [_homepod(), _apple_tv()]
    for record in records:
        await _announce(scenario, provider, record)

    assert provider.get_player(HOMEPOD_PROTOCOL_ID) is None
    apple_tv = provider.get_player(APPLE_TV_PROTOCOL_ID)
    assert apple_tv is not None
    assert [speaker.protocol_id for speaker in apple_tv.speakers] == [HOMEPOD_PROTOCOL_ID]
    state = scenario.player(_player_of(apple_tv).player_id)
    assert state is not None
    assert state.name == "Study"
    # one HomePod makes no multi-channel player
    assert state.type == PlayerType.PLAYER
    assert state.channel_layout is None
    # the Apple TV takes part in the sessions of the room, so it is paired as a plain one is
    assert state.setup_reason == "pairing_required"
    assert state.available is False
    assert [player.name for player in scenario.visible_players()] == ["Study"]


async def test_an_apple_tv_connects_to_a_homepod_that_is_found_after_it(
    scenario: Scenario, provider: AirPlayProvider, apple_controls: AsyncMock
) -> None:
    """The Apple TV, which controls the volume of its HomePod, connects once it is found."""
    await _announce(scenario, provider, _apple_tv())
    await scenario.idle()
    apple_controls.reset_mock()

    await _announce(scenario, provider, _homepod())
    await scenario.idle()

    apple_controls.assert_awaited_once()


@pytest.mark.usefixtures("apple_controls")
async def test_an_apple_tv_with_a_pair_of_homepods_is_a_stereo_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A stereo pair as the speakers of an Apple TV makes it a multi-channel player."""
    await _announce(scenario, provider, _apple_tv(size=3))
    await _announce(
        scenario,
        provider,
        _homepod(2, device_id=SECOND_HOMEPOD_ID, address="192.168.1.62", size=3),
    )
    await _announce(scenario, provider, _homepod(1, size=3))

    apple_tv = provider.get_player(APPLE_TV_PROTOCOL_ID)
    assert apple_tv is not None
    assert [speaker.protocol_id for speaker in apple_tv.speakers] == [
        HOMEPOD_PROTOCOL_ID,
        SECOND_HOMEPOD_PROTOCOL_ID,
    ]
    state = scenario.player(_player_of(apple_tv).player_id)
    assert state is not None
    assert state.type == PlayerType.MULTI_CHANNEL
    assert state.channel_layout == ChannelLayout.STEREO


@pytest.mark.usefixtures("apple_controls")
async def test_the_player_a_homepod_had_goes_once_its_apple_tv_names_it(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    The player of a HomePod that joined a set is removed, on what both records say only.

    A HomePod that names a set nobody carries yet, or an Apple TV of another set, removes
    nothing; nor does discovery offering the HomePod again bring its player back.
    """
    old_player_id = _player_of(await _announce(scenario, provider, _homepod(None))).player_id

    # the HomePod joins a set while the server runs, before its Apple TV is seen
    assert await _announce(scenario, provider, _homepod()) is None
    assert await scenario.player_config(old_player_id) is not None
    await _announce(scenario, provider, _apple_tv(set_id="0B6E3D2C-1A90-4F77-8E25-6D4C3B2A1908"))
    assert await scenario.player_config(old_player_id) is not None

    await _announce(scenario, provider, _apple_tv())

    assert scenario.player(old_player_id) is None
    assert await scenario.player_config(old_player_id) is None
    assert await _announce(scenario, provider, _homepod()) is None
    assert await scenario.player_config(old_player_id) is None


@pytest.mark.usefixtures("apple_controls")
async def test_a_homepod_that_is_gone_keeps_the_player_it_had(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A speaker that is not on the network is not named by its set, so nothing is removed."""
    old_player_id = _player_of(await _announce(scenario, provider, _homepod(None))).player_id
    assert await _announce(scenario, provider, _homepod()) is None
    await _homepod_gone(provider)
    await scenario.settle()

    apple_tv = await _announce(scenario, provider, _apple_tv())

    assert apple_tv is not None
    assert apple_tv.speakers == []
    assert await scenario.player_config(old_player_id) is not None


@pytest.mark.usefixtures("apple_controls")
async def test_a_disabled_player_of_a_homepod_is_removed_once_its_set_names_it(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """The HomePod is a speaker of its set also while the user had disabled its old player."""
    old_player_id = _player_of(await _announce(scenario, provider, _homepod(None))).player_id
    await scenario.disable(old_player_id)

    await _announce(scenario, provider, _homepod())
    apple_tv = await _announce(scenario, provider, _apple_tv())

    assert apple_tv is not None
    assert [speaker.protocol_id for speaker in apple_tv.speakers] == [HOMEPOD_PROTOCOL_ID]
    assert await scenario.player_config(old_player_id) is None


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("apple_tv_first", [True, False])
async def test_the_homepod_of_a_disabled_apple_tv_is_a_player_of_its_own(
    scenario: Scenario, provider: AirPlayProvider, apple_tv_first: bool
) -> None:
    """Disabling the player of the set gives its HomePod back; enabling it takes it again."""
    apple_tv_player_id = _player_of(await _announce(scenario, provider, _apple_tv())).player_id
    await _announce(scenario, provider, _homepod())
    assert provider.get_player(HOMEPOD_PROTOCOL_ID) is None

    await scenario.disable(apple_tv_player_id)

    homepod_player_id = _player_of(provider.get_player(HOMEPOD_PROTOCOL_ID)).player_id
    # discovery offering both again changes nothing while the Apple TV stays disabled
    assert await _announce(scenario, provider, _apple_tv()) is None
    assert _player_of(await _announce(scenario, provider, _homepod())).player_id == (
        homepod_player_id
    )

    await scenario.enable(apple_tv_player_id)
    # discovery replays the records in any order
    records = [_apple_tv(), _homepod()] if apple_tv_first else [_homepod(), _apple_tv()]
    for record in records:
        await _announce(scenario, provider, record)

    assert provider.get_player(HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(homepod_player_id) is None


@pytest.mark.usefixtures("apple_controls")
async def test_a_homepod_seen_before_its_disabled_apple_tv_is_a_player_of_its_own(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """After a restart the HomePod can be seen first: the disabled Apple TV gives it back."""
    apple_tv_player_id = _player_of(await _announce(scenario, provider, _apple_tv())).player_id
    await scenario.disable(apple_tv_player_id)
    # what a restarted provider knows: nothing about the set yet
    provider._set_carriers.clear()

    assert await _announce(scenario, provider, _homepod()) is None
    await _announce(scenario, provider, _apple_tv())

    assert provider.get_player(HOMEPOD_PROTOCOL_ID) is not None
    assert provider._speakers == {}


@pytest.mark.usefixtures("apple_controls")
async def test_a_homepod_that_leaves_its_set_is_found_as_a_new_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A HomePod whose record no longer names the set is a player of its own again."""
    apple_tv = await _announce(scenario, provider, _apple_tv())
    await _announce(scenario, provider, _homepod())

    homepod = await _announce(scenario, provider, _homepod(None))

    assert homepod is not None
    assert _player_of(homepod) is not _player_of(apple_tv)
    assert apple_tv is not None
    assert apple_tv.speakers == []


@pytest.mark.usefixtures("apple_controls")
async def test_the_homepod_of_an_apple_tv_that_is_gone_stays_a_speaker(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Without its Apple TV the room is unavailable, and the HomePod is still no player."""
    apple_tv_player_id = _player_of(await _announce(scenario, provider, _apple_tv())).player_id
    await _announce(scenario, provider, _homepod())

    await provider.on_mdns_service_state_change(
        f"AABBCC001101@Apple TV Study.{RAOP_DISCOVERY_TYPE}", ServiceStateChange.Removed, None
    )
    await scenario.settle()

    room = scenario.player(apple_tv_player_id)
    assert room is not None
    assert room.available is False
    assert await _announce(scenario, provider, _homepod()) is None


@pytest.mark.usefixtures("apple_controls")
async def test_a_homepod_that_goes_offline_keeps_the_stream_it_plays(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A speaker whose records go away plays on for its set until its stream ends.

    A stream that really lost its device ends by itself, and stops its set with it.
    """
    apple_tv = await _announce(scenario, provider, _apple_tv())
    await _announce(scenario, provider, _homepod())
    speaker = provider._speakers[HOMEPOD_PROTOCOL_ID]
    session = MagicMock(remove_client=AsyncMock())
    speaker.stream = MagicMock(running=True, session=session)

    await _homepod_gone(provider)

    assert apple_tv is not None
    assert apple_tv.speakers == [speaker]
    session.remove_client.assert_not_awaited()
    speaker.stream.running = False
    assert apple_tv.speakers == []


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("homepods_only", [False, True])
async def test_a_homepod_that_goes_offline_takes_the_commands_of_its_set_while_it_plays(
    scenario: Scenario, provider: AirPlayProvider, homepods_only: bool
) -> None:
    """The volume and a stop of a set reach a speaker whose records went away while it plays."""
    apple_tv = await _announce(scenario, provider, _apple_tv())
    await _announce(scenario, provider, _homepod())
    assert apple_tv is not None
    scenario.mass.config.set_protocol_value(APPLE_TV_PROTOCOL_ID, CONF_HOMEPODS_ONLY, homepods_only)
    speaker = provider._speakers[HOMEPOD_PROTOCOL_ID]
    session = MagicMock(stop=AsyncMock(), remove_client=AsyncMock())
    speaker.stream = MagicMock(
        running=True, session=session, send_cli_command=AsyncMock(return_value=True)
    )
    if not homepods_only:
        apple_tv.stream = MagicMock(running=True, session=session, send_cli_command=AsyncMock())
    await _homepod_gone(provider)

    await apple_tv.volume_set(5)
    await apple_tv.stop()

    speaker.stream.send_cli_command.assert_awaited_once_with("VOLUME=5")
    session.stop.assert_awaited_once()


@pytest.mark.usefixtures("apple_controls")
async def test_only_a_fresh_airplay_record_brings_a_homepod_back_into_its_set(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    After a goodbye the old _airplay record of a HomePod is no evidence of its set.

    Its _raop record coming back says nothing about the set, so its old player stays until
    a current _airplay record names the set again.
    """
    old_player_id = _player_of(await _announce(scenario, provider, _homepod(None))).player_id
    assert await _announce(scenario, provider, _homepod()) is None
    await _homepod_gone(provider)
    await provider.on_mdns_service_state_change(
        _homepod_raop().name, ServiceStateChange.Added, _homepod_raop()
    )
    await scenario.settle()

    apple_tv = await _announce(scenario, provider, _apple_tv())

    assert apple_tv is not None
    assert apple_tv.speakers == []
    assert await scenario.player_config(old_player_id) is not None

    await _announce(scenario, provider, _homepod())

    assert [speaker.protocol_id for speaker in apple_tv.speakers] == [HOMEPOD_PROTOCOL_ID]
    assert await scenario.player_config(old_player_id) is None


@pytest.mark.usefixtures("apple_controls")
async def test_the_goodbye_of_the_airplay_record_of_a_homepod_takes_it_out_of_its_set(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """The _airplay record of a speaker going away is as good as a goodbye of the device."""
    apple_tv = await _announce(scenario, provider, _apple_tv())
    homepod = _homepod()
    await _announce(scenario, provider, homepod)

    await provider.on_mdns_service_state_change(homepod.name, ServiceStateChange.Removed, None)
    await scenario.settle()

    assert apple_tv is not None
    assert apple_tv.speakers == []


@pytest.mark.usefixtures("apple_controls")
async def test_a_homepod_that_is_back_joins_the_music_its_set_plays(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A speaker that was away when its set started is added to the session once it is back."""
    await _announce(scenario, provider, _apple_tv(size=3))
    await _announce(scenario, provider, _homepod(1, size=3))
    await _announce(
        scenario, provider, _homepod(2, device_id=SECOND_HOMEPOD_ID, address="192.168.1.62", size=3)
    )
    first = provider._speakers[HOMEPOD_PROTOCOL_ID]
    second = provider._speakers[SECOND_HOMEPOD_PROTOCOL_ID]
    await _homepod_gone(provider, SECOND_HOMEPOD_ID)
    # the set started on the speaker that was there
    session = MagicMock(add_client=AsyncMock(), remove_client=AsyncMock())
    session.sync_clients = [first]
    first.stream = MagicMock(running=True, session=session)

    await _announce(
        scenario, provider, _homepod(2, device_id=SECOND_HOMEPOD_ID, address="192.168.1.62", size=3)
    )

    session.add_client.assert_awaited_once_with(second, returning=True)
    # a record that only repeats what is known adds nothing
    await _announce(
        scenario, provider, _homepod(2, device_id=SECOND_HOMEPOD_ID, address="192.168.1.62", size=3)
    )
    session.add_client.assert_awaited_once()


@pytest.mark.usefixtures("apple_controls")
async def test_a_homepod_seen_for_the_first_time_joins_the_music_its_set_plays(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A speaker that turns up while its set plays, never seen before, is added to the session."""
    await _announce(scenario, provider, _apple_tv(size=3))
    await _announce(scenario, provider, _homepod(1, size=3))
    first = provider._speakers[HOMEPOD_PROTOCOL_ID]
    session = MagicMock(add_client=AsyncMock(), remove_client=AsyncMock())
    session.sync_clients = [first]
    first.stream = MagicMock(running=True, session=session)

    await _announce(
        scenario, provider, _homepod(2, device_id=SECOND_HOMEPOD_ID, address="192.168.1.62", size=3)
    )

    session.add_client.assert_awaited_once_with(
        provider._speakers[SECOND_HOMEPOD_PROTOCOL_ID], returning=True
    )


@pytest.mark.usefixtures("apple_controls")
async def test_an_apple_tv_that_gets_or_loses_a_set_while_it_runs_follows_it(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A plain Apple TV whose record starts naming a set is the player of that set, and back."""
    plain = _set_device(
        "Apple TV Study", APPLE_TV_ID, "192.168.1.60", None, model="AppleTV14,1", flags="0x644"
    )
    apple_tv = await _announce(scenario, provider, plain)
    assert apple_tv is not None
    player_id = _player_of(apple_tv).player_id
    await _announce(scenario, provider, _homepod())
    # the bridge follows the devices the player plays on both times
    update = cast("MagicMock", provider._bridge_manager.update_endpoints)
    update.reset_mock()

    assert await _announce(scenario, provider, _apple_tv()) is apple_tv
    assert [speaker.protocol_id for speaker in apple_tv.speakers] == [HOMEPOD_PROTOCOL_ID]
    state = scenario.player(player_id)
    assert state is not None
    assert state.name == "Study"
    update.assert_called_with(APPLE_TV_PROTOCOL_ID)
    update.reset_mock()

    assert await _announce(scenario, provider, plain) is apple_tv
    assert apple_tv.carries_set is False
    state = scenario.player(player_id)
    assert state is not None
    assert state.name == "Apple TV Study"
    update.assert_called_with(APPLE_TV_PROTOCOL_ID)


@pytest.mark.usefixtures("apple_controls")
async def test_the_option_of_a_room_shows_at_once(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Switching the option of a room changes what its player reports straight away."""
    apple_tv = await _announce(scenario, provider, _apple_tv())
    await _announce(scenario, provider, _homepod())
    assert apple_tv is not None
    player_id = _player_of(apple_tv).player_id
    # the Apple TV is paired, so the room plays with or without it
    scenario.mass.config.set_protocol_setup_value(
        APPLE_TV_PROTOCOL_ID, CONF_AIRPLAY_CREDENTIALS, "a" * 192
    )
    apple_tv.update_state(force_update=True)
    await scenario.settle()

    for value in (True, False):
        await scenario.mass.players.set_option(player_id, CONF_HOMEPODS_ONLY, value)
        await scenario.settle()
        state = scenario.player(player_id)
        assert state is not None
        assert [(option.key, option.value) for option in state.options] == [
            (CONF_HOMEPODS_ONLY, value)
        ]


@pytest.mark.usefixtures("apple_controls")
async def test_the_goodbye_of_the_airplay_record_of_an_apple_tv_keeps_the_player_of_its_homepod(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    Without a current record of the Apple TV, its last one is no evidence of its set.

    A HomePod that names the set meanwhile keeps the player it had until the record of the
    Apple TV is back.
    """
    old_player_id = _player_of(await _announce(scenario, provider, _homepod(None))).player_id
    await _announce(scenario, provider, _apple_tv())
    await provider.on_mdns_service_state_change(_apple_tv().name, ServiceStateChange.Removed, None)
    await scenario.settle()

    assert await _announce(scenario, provider, _homepod()) is None
    assert await scenario.player_config(old_player_id) is not None

    await _announce(scenario, provider, _apple_tv())

    assert await scenario.player_config(old_player_id) is None


@pytest.mark.usefixtures("apple_controls")
async def test_an_unpaired_room_is_set_up_to_play_on_its_homepods_only(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    The setup of a room whose Apple TV is not paired offers to play on the HomePods only.

    Taken, the room plays without pairing, and its option is switched like any other.
    """
    apple_tv = await _announce(scenario, provider, _apple_tv())
    await _announce(scenario, provider, _homepod())
    player_id = _player_of(apple_tv).player_id
    state = scenario.player(player_id)
    assert state is not None
    assert (state.available, state.setup_reason) == (False, "pairing_required")

    with patch.object(AirPlayPlayer, "_run_protocol_pairing", AsyncMock(return_value=False)):
        step = await scenario.mass.config.setup_player(player_id)
        assert step.step_id == "homepods_only_offer"
        step = await scenario.mass.config.submit_setup_flow(
            step.flow_id, {CONF_HOMEPODS_ONLY: True}
        )
        await scenario.settle()
    assert step.type == FlowStepType.FINISH
    # the config controller leaves its sweep of idle flows armed when the server stops
    if (sweep_handle := scenario.mass.config._flow_sweep_handle) is not None:
        sweep_handle.cancel()

    state = scenario.player(player_id)
    assert state is not None
    assert (state.available, state.needs_setup) == (True, False)
    assert [(option.key, option.value) for option in state.options] == [(CONF_HOMEPODS_ONLY, True)]

    await scenario.mass.players.set_option(player_id, CONF_HOMEPODS_ONLY, False)
    await scenario.settle()
    state = scenario.player(player_id)
    assert state is not None
    assert state.setup_reason == "pairing_required"


# A stereo pair of HomePods without an Apple TV (ids, names and addresses made up): both carry
# the id of the pair. While nobody plays to it the group id has its idle pair form, which tells
# no role: once the pair settled, both HomePods read the same one.
PAIR_ID = "7C1E5A20-3B4D-4F6A-9E8C-1D2F3A4B5C6D"
PAIR_SHARED_ID = "B3C4D5E6-0000-4000-8000-0000000000AA"
OUR_GROUP = "6D0A1F2B-3C4D-4E5F-8A9B-0C1D2E3F4A5B"
FIRST_HOMEPOD_ID = "AA:BB:CC:00:33:01"
FIRST_HOMEPOD_PROTOCOL_ID = "apaabbcc003301"
SECOND_PAIR_HOMEPOD_ID = "AA:BB:CC:00:33:02"
SECOND_PAIR_HOMEPOD_PROTOCOL_ID = "apaabbcc003302"


def _pair_homepod(
    device_id: str, digit: int | None, *, playing: bool = False, settled: bool = False
) -> AsyncServiceInfo:
    """
    Return the _airplay._tcp record of a HomePod of the stereo pair.

    :param device_id: The device id of the HomePod.
    :param digit: The digit of its idle group id while the pair settles, None for a HomePod
        outside the pair.
    :param playing: Whether a sender plays to the pair, which takes its group id.
    :param settled: Whether the pair settled, so that both HomePods read the same group id.
    """
    properties = {
        "deviceid": device_id,
        "model": "AudioAccessory5,1",
        "features": "0x4A7FDFD5,0x3C177FDE",
        "flags": "0xa0c04",
        "srcvers": "1005.13.2",
        "gid": f"5A1B2C3D-0000-4000-8000-{device_id.replace(':', '')}",
    }
    if digit is not None:
        idle = (
            f"{PAIR_ID}+0+{PAIR_SHARED_ID}" if settled else f"{PAIR_ID}+{digit}+{properties['gid']}"
        )
        properties |= {"tsid": PAIR_ID, "gpn": "Loft", "gid": OUR_GROUP if playing else idle}
    return AsyncServiceInfo(
        AIRPLAY_DISCOVERY_TYPE,
        f"HomePod {device_id[-2:]}.{AIRPLAY_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton(f"192.168.1.{70 + int(device_id[-1])}")],
        port=7000,
        properties=properties,
    )


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_speaker_first", [True, False])
async def test_a_stereo_pair_of_homepods_is_one_player_named_after_the_room(
    scenario: Scenario, provider: AirPlayProvider, first_speaker_first: bool
) -> None:
    """The first HomePod of a pair is the player of the pair; the other is its speaker."""
    records = [_pair_homepod(FIRST_HOMEPOD_ID, 0), _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1)]
    for record in records if first_speaker_first else reversed(records):
        await _announce(scenario, provider, record)

    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert [speaker.protocol_id for speaker in pair.speakers] == [SECOND_PAIR_HOMEPOD_PROTOCOL_ID]
    assert pair.endpoints == [pair, *pair.speakers]
    state = scenario.player(_player_of(pair).player_id)
    assert state is not None
    assert (state.name, state.type, state.channel_layout) == (
        "Loft",
        PlayerType.MULTI_CHANNEL,
        ChannelLayout.STEREO,
    )
    # HomePods take no pairing, and a pair has no Apple TV to leave out
    assert state.needs_setup is False
    assert state.options == []


@pytest.mark.usefixtures("apple_controls")
async def test_a_pair_found_during_a_session_removes_nothing_until_its_records_are_idle(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A pair found while a sender plays to it is decided at once, but nothing is removed yet.

    Both HomePods have players of their own, so the one with the lowest id carries the pair.
    The player the second HomePod had before goes only once both records are in their idle
    pair form.
    """
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, None))
    old_player_id = _player_of(
        await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, None))
    ).player_id
    # the pair is found while a sender plays to it: no group id has its idle pair form
    for device_id in (FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID):
        await _announce(scenario, provider, _pair_homepod(device_id, 0, playing=True))
    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert list(provider._speakers) == [SECOND_PAIR_HOMEPOD_PROTOCOL_ID]
    assert await scenario.player_config(old_player_id) is not None

    for device_id in (FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID):
        await _announce(scenario, provider, _pair_homepod(device_id, 0, settled=True))
    assert provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID) is pair
    assert await scenario.player_config(old_player_id) is None
    player_id = _player_of(pair).player_id

    # a session afterwards changes nothing, whatever its group id reads
    for device_id in (SECOND_PAIR_HOMEPOD_ID, FIRST_HOMEPOD_ID):
        await _announce(scenario, provider, _pair_homepod(device_id, 0, playing=True))
    assert provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID) is pair
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert [speaker.protocol_id for speaker in pair.speakers] == [SECOND_PAIR_HOMEPOD_PROTOCOL_ID]
    state = scenario.player(player_id)
    assert state is not None
    assert state.type == PlayerType.MULTI_CHANNEL


@pytest.mark.usefixtures("apple_controls")
async def test_a_homepod_that_leaves_its_pair_is_found_as_a_new_player(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A HomePod whose record no longer names the pair is a player of its own again."""
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0))
    await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1))

    homepod = await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, None))

    assert homepod is not None
    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert pair.speakers == []


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("telling", [FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID])
async def test_a_pair_formed_again_during_a_session_removes_nothing_until_both_are_idle(
    scenario: Scenario, provider: AirPlayProvider, telling: str
) -> None:
    """
    Its player enabled while a sender plays to the pair, it takes its HomePod back at once.

    The player that HomePod had meanwhile is only removed once both current records are in
    their idle pair form: one is not enough.
    """
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0))
    await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1))
    pair_player_id = _player_of(provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)).player_id
    await scenario.disable(pair_player_id)
    homepod_player_id = _player_of(provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID)).player_id

    await scenario.enable(pair_player_id)
    for device_id, role in ((FIRST_HOMEPOD_ID, 0), (SECOND_PAIR_HOMEPOD_ID, 1)):
        await _announce(
            scenario, provider, _pair_homepod(device_id, role, playing=device_id != telling)
        )

    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(homepod_player_id) is not None

    for device_id, role in ((FIRST_HOMEPOD_ID, 0), (SECOND_PAIR_HOMEPOD_ID, 1)):
        await _announce(scenario, provider, _pair_homepod(device_id, role))

    assert await scenario.player_config(homepod_player_id) is None


@pytest.mark.usefixtures("apple_controls")
async def test_the_goodbye_of_the_airplay_record_of_a_pair_keeps_the_player_of_its_homepod(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """After the record of the first HomePod said goodbye, the second keeps its player."""
    old_player_id = _player_of(
        await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, None))
    ).player_id
    # the first HomePod carries the pair since earlier on
    provider._pair_carriers[PAIR_ID] = FIRST_HOMEPOD_PROTOCOL_ID
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0))
    await provider.on_mdns_service_state_change(
        _pair_homepod(FIRST_HOMEPOD_ID, 0).name, ServiceStateChange.Removed, None
    )
    await scenario.settle()

    assert await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1)) is None
    assert await scenario.player_config(old_player_id) is not None

    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0))

    assert await scenario.player_config(old_player_id) is None


async def _form_pair(scenario: Scenario, provider: AirPlayProvider) -> str:
    """Form the stereo pair, the first HomePod carrying it; return the id of its player."""
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0))
    await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1))
    player_id = _player_of(provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)).player_id
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    return player_id


async def _swap_roles(
    scenario: Scenario, provider: AirPlayProvider, *, first_homepod_first: bool
) -> None:
    """Hand the provider records of the pair with the digits of their group ids swapped."""
    records = [_pair_homepod(FIRST_HOMEPOD_ID, 1), _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 0)]
    for record in records if first_homepod_first else reversed(records):
        await _announce(scenario, provider, record)


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
async def test_a_pair_whose_roles_swap_keeps_its_room(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool
) -> None:
    """Left and right swapped in the Home app, the HomePod that carries the pair keeps it."""
    room_player_id = await _form_pair(scenario, provider)

    await _swap_roles(scenario, provider, first_homepod_first=first_homepod_first)

    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert _player_of(pair).player_id == room_player_id
    assert [speaker.protocol_id for speaker in pair.speakers] == [SECOND_PAIR_HOMEPOD_PROTOCOL_ID]
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(room_player_id) is not None


@pytest.mark.usefixtures("apple_controls")
async def test_a_pair_made_the_speakers_of_an_apple_tv_loses_its_room(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    A HomePod pair made the speakers of an Apple TV is played by the room of the Apple TV.

    The room the pair had is the old player of its first HomePod, and goes like that of any
    speaker of the set.
    """
    pair_room_id = await _form_pair(scenario, provider)
    assert scenario.mass.config.get(f"players/{pair_room_id}/player_type") == (
        PlayerType.MULTI_CHANNEL
    )

    apple_tv = await _announce(scenario, provider, _apple_tv(size=3))
    for position, device_id in enumerate((FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID), start=1):
        await _announce(
            scenario,
            provider,
            _homepod(
                position,
                device_id=device_id,
                address=f"192.168.1.{70 + int(device_id[-1])}",
                size=3,
            ),
        )

    assert apple_tv is not None
    assert [speaker.protocol_id for speaker in apple_tv.speakers] == [
        FIRST_HOMEPOD_PROTOCOL_ID,
        SECOND_PAIR_HOMEPOD_PROTOCOL_ID,
    ]
    assert await scenario.player_config(pair_room_id) is None


@pytest.mark.usefixtures("apple_controls")
async def test_the_bridges_follow_a_pair_that_forms_and_breaks_up(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """
    The HomePod that carries a pair keeps its bridge, which follows what it plays on.

    The other HomePod gives its bridge up while it is in the pair, and gets one again once
    the pair is broken up.
    """
    for device_id in (FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID):
        await _announce(scenario, provider, _pair_homepod(device_id, None))
    bridges = cast("MagicMock", provider._bridge_manager)
    bridges.reset_mock()

    await _form_pair(scenario, provider)

    cast("AsyncMock", bridges.remove_bridge).assert_any_await(SECOND_PAIR_HOMEPOD_PROTOCOL_ID)
    bridges.update_endpoints.assert_called_with(FIRST_HOMEPOD_PROTOCOL_ID)
    bridges.reset_mock()

    for device_id in (FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID):
        await _announce(scenario, provider, _pair_homepod(device_id, None))

    bridges.update_endpoints.assert_any_call(FIRST_HOMEPOD_PROTOCOL_ID)
    evaluated = [
        call.args[0] for call in cast("AsyncMock", bridges.evaluate_bridge).await_args_list
    ]
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) in evaluated


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
async def test_a_pair_broken_up_from_its_carrier_first_removes_the_player_of_meanwhile(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool
) -> None:
    """
    A pair taken apart and formed again loses the player its second HomePod had in between.

    Also when the record of its carrier left the pair first, and the second HomePod is back first.
    """
    room_player_id = await _form_pair(scenario, provider)
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, None))
    meanwhile = _player_of(
        await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, None))
    ).player_id

    records = [_pair_homepod(FIRST_HOMEPOD_ID, 0), _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1)]
    for record in records if first_homepod_first else reversed(records):
        await _announce(scenario, provider, record)

    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert _player_of(pair).player_id == room_player_id
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(meanwhile) is None


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
async def test_a_homepod_back_in_its_pair_in_the_other_role_loses_its_player_of_meanwhile(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool
) -> None:
    """
    A HomePod that left its pair and came back with the digits swapped loses the player it had.

    The HomePod that carries the pair keeps it, whatever its own record tells by then.
    """
    room_player_id = await _form_pair(scenario, provider)
    meanwhile = _player_of(
        await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, None))
    ).player_id

    await _swap_roles(scenario, provider, first_homepod_first=first_homepod_first)

    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(meanwhile) is None
    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert _player_of(pair).player_id == room_player_id


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
async def test_a_pair_whose_roles_swapped_across_a_restart_keeps_its_room(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool
) -> None:
    """After a restart the HomePod whose player is the room of the pair carries it again."""
    room_player_id = await _form_pair(scenario, provider)
    stored_type = scenario.mass.config.get(f"players/{room_player_id}/player_type")
    assert stored_type == PlayerType.MULTI_CHANNEL
    # what a restarted provider knows: nothing about the pair
    await scenario.mass.players.unregister(FIRST_HOMEPOD_PROTOCOL_ID)
    await scenario.settle()
    for kept in (
        provider._speakers,
        provider._set_carriers,
        provider._pair_records,
        provider._pair_carriers,
    ):
        kept.clear()

    await _swap_roles(scenario, provider, first_homepod_first=first_homepod_first)

    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert _player_of(pair).player_id == room_player_id
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(room_player_id) is not None


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("playing", [False, True])
async def test_a_pair_of_which_one_homepod_had_a_player_is_carried_by_that_one(
    scenario: Scenario, provider: AirPlayProvider, playing: bool
) -> None:
    """
    The only HomePod of a pair with a player of its own carries the pair, and nothing is removed.

    It is decided at once, whatever the group ids read, also while a sender plays to the pair.
    """
    known_player_id = _player_of(
        await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, None))
    ).player_id

    for device_id, role in ((FIRST_HOMEPOD_ID, 0), (SECOND_PAIR_HOMEPOD_ID, 1)):
        await _announce(scenario, provider, _pair_homepod(device_id, role, playing=playing))

    pair = provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert _player_of(pair).player_id == known_player_id
    assert [speaker.protocol_id for speaker in pair.speakers] == [FIRST_HOMEPOD_PROTOCOL_ID]
    assert provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(known_player_id) is not None


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
@pytest.mark.parametrize("playing", [False, True])
async def test_a_pair_formed_while_running_keeps_its_room_across_a_restart(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool, playing: bool
) -> None:
    """
    Two HomePods that had players of their own and formed a pair keep its room after a restart.

    The room is still stored as the player it was before the pair formed, but only the HomePod
    that carries the pair still has a stored player: it carries it again, whatever the group
    ids read, also while a sender plays to the pair.
    """
    for device_id in (FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID):
        await _announce(scenario, provider, _pair_homepod(device_id, None))
    room_player_id = _player_of(provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)).player_id
    absorbed_player_id = _player_of(provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID)).player_id
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0))
    await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1))
    assert await scenario.player_config(absorbed_player_id) is None
    stored_type = scenario.mass.config.get(f"players/{room_player_id}/player_type")
    assert stored_type == PlayerType.PLAYER
    # what a restarted provider knows: nothing about the pair
    await scenario.mass.players.unregister(FIRST_HOMEPOD_PROTOCOL_ID)
    await scenario.settle()
    for kept in (
        provider._speakers,
        provider._set_carriers,
        provider._pair_records,
        provider._pair_carriers,
    ):
        kept.clear()

    records = [
        _pair_homepod(FIRST_HOMEPOD_ID, 1, playing=playing),
        _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 0, playing=playing),
    ]
    for record in records if first_homepod_first else reversed(records):
        await _announce(scenario, provider, record)

    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert _player_of(pair).player_id == room_player_id
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert await scenario.player_config(room_player_id) is not None


def _settled_pair(*, first_homepod_first: bool) -> list[AsyncServiceInfo]:
    """
    Return the records of the settled pair, which both read the same group id.

    :param first_homepod_first: Whether the record of the HomePod with the lowest id comes first.
    """
    records = [
        _pair_homepod(FIRST_HOMEPOD_ID, 0, settled=True),
        _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 0, settled=True),
    ]
    return records if first_homepod_first else records[::-1]


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
@pytest.mark.parametrize("stored", ["none", "both", "first", "second"])
async def test_a_settled_pair_is_carried_by_its_only_stored_homepod_or_else_the_lowest_id(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool, stored: str
) -> None:
    """
    The records of a settled pair tell no roles, yet the pair is one player.

    The only HomePod with a stored player carries it. With none or both stored (an upgrade
    from a server without pairs) the one with the lowest id does, and the player the other
    one had is removed.
    """
    old_player_ids: dict[str, str] = {}
    for device_id, protocol_id, which in (
        (FIRST_HOMEPOD_ID, FIRST_HOMEPOD_PROTOCOL_ID, "first"),
        (SECOND_PAIR_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_PROTOCOL_ID, "second"),
    ):
        if stored in ("both", which):
            homepod = await _announce(scenario, provider, _pair_homepod(device_id, None))
            old_player_ids[protocol_id] = _player_of(homepod).player_id

    for record in _settled_pair(first_homepod_first=first_homepod_first):
        await _announce(scenario, provider, record)

    carrier, speaker = (
        (SECOND_PAIR_HOMEPOD_PROTOCOL_ID, FIRST_HOMEPOD_PROTOCOL_ID)
        if stored == "second"
        else (FIRST_HOMEPOD_PROTOCOL_ID, SECOND_PAIR_HOMEPOD_PROTOCOL_ID)
    )
    pair = provider.get_player(carrier)
    assert pair is not None
    assert [homepod.protocol_id for homepod in pair.speakers] == [speaker]
    assert provider.get_player(speaker) is None
    state = scenario.player(_player_of(pair).player_id)
    assert state is not None
    assert (state.type, state.channel_layout) == (PlayerType.MULTI_CHANNEL, ChannelLayout.STEREO)
    if carrier in old_player_ids:
        assert _player_of(pair).player_id == old_player_ids[carrier]
    if speaker in old_player_ids:
        assert await scenario.player_config(old_player_ids[speaker]) is None


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
@pytest.mark.parametrize("stored", ["none", "both"])
async def test_a_settled_pair_keeps_its_carrier_across_a_restart(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool, stored: str
) -> None:
    """After a restart the HomePod that carried the settled pair carries it again."""
    if stored == "both":
        for device_id in (FIRST_HOMEPOD_ID, SECOND_PAIR_HOMEPOD_ID):
            await _announce(scenario, provider, _pair_homepod(device_id, None))
    for record in _settled_pair(first_homepod_first=first_homepod_first):
        await _announce(scenario, provider, record)
    room_player_id = _player_of(provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)).player_id
    # what a restarted provider knows: nothing about the pair
    await scenario.mass.players.unregister(FIRST_HOMEPOD_PROTOCOL_ID)
    await scenario.settle()
    for kept in (
        provider._speakers,
        provider._set_carriers,
        provider._pair_records,
        provider._pair_carriers,
    ):
        kept.clear()

    for record in _settled_pair(first_homepod_first=not first_homepod_first):
        await _announce(scenario, provider, record)

    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert _player_of(pair).player_id == room_player_id
    assert [speaker.protocol_id for speaker in pair.speakers] == [SECOND_PAIR_HOMEPOD_PROTOCOL_ID]
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("first_homepod_first", [True, False])
async def test_left_and_right_swapped_on_a_settled_pair_change_nothing(
    scenario: Scenario, provider: AirPlayProvider, first_homepod_first: bool
) -> None:
    """A swap of left and right shows in no record of a settled pair, and changes nothing."""
    for record in _settled_pair(first_homepod_first=first_homepod_first):
        await _announce(scenario, provider, record)
    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    room_player_id = _player_of(pair).player_id

    for record in _settled_pair(first_homepod_first=not first_homepod_first):
        await _announce(scenario, provider, record)

    assert provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID) is pair
    assert _player_of(pair).player_id == room_player_id
    assert [speaker.protocol_id for speaker in pair.speakers] == [SECOND_PAIR_HOMEPOD_PROTOCOL_ID]
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None
    assert provider._pair_carriers == {PAIR_ID: FIRST_HOMEPOD_PROTOCOL_ID}


@pytest.mark.usefixtures("apple_controls")
async def test_a_raop_record_whose_airplay_record_is_not_found_keeps_its_pair_waiting(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A lookup that finds no AirPlay record for a HomePod's RAOP record is no goodbye."""
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0, settled=True))
    # the fixture's lookup finds nothing, as when the AirPlay name differs from the RAOP one
    raop = _homepod_raop(FIRST_HOMEPOD_ID)
    await provider.on_mdns_service_state_change(raop.name, ServiceStateChange.Added, raop)
    await scenario.settle()

    await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 0, settled=True))

    pair = provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID)
    assert pair is not None
    assert [speaker.protocol_id for speaker in pair.speakers] == [SECOND_PAIR_HOMEPOD_PROTOCOL_ID]
    assert provider.get_player(SECOND_PAIR_HOMEPOD_PROTOCOL_ID) is None


@pytest.mark.usefixtures("apple_controls")
@pytest.mark.parametrize("goodbye", ["airplay", "raop"])
async def test_a_homepod_that_said_goodbye_is_not_set_up_from_its_old_record(
    scenario: Scenario, provider: AirPlayProvider, goodbye: str
) -> None:
    """A record that said goodbye decides nothing about the pair when its partner shows up."""
    await _announce(scenario, provider, _pair_homepod(FIRST_HOMEPOD_ID, 0))
    if goodbye == "airplay":
        await provider.on_mdns_service_state_change(
            _pair_homepod(FIRST_HOMEPOD_ID, 0).name, ServiceStateChange.Removed, None
        )
    else:
        await _homepod_gone(provider, FIRST_HOMEPOD_ID)
    await scenario.settle()

    await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, 1))

    assert provider.get_player(FIRST_HOMEPOD_PROTOCOL_ID) is None
    assert provider._pair_carriers == {}


@pytest.mark.usefixtures("apple_controls")
async def test_the_room_of_a_pair_is_never_taken_for_the_old_player_of_a_speaker(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A speaker whose stored player is a multi-channel room keeps it, whatever the records say."""
    old_player_id = _player_of(
        await _announce(scenario, provider, _pair_homepod(SECOND_PAIR_HOMEPOD_ID, None))
    ).player_id
    rooms = {FIRST_HOMEPOD_PROTOCOL_ID, SECOND_PAIR_HOMEPOD_PROTOCOL_ID}

    with patch.object(provider, "has_stored_room", side_effect=rooms.__contains__):
        await _form_pair(scenario, provider)

    assert await scenario.player_config(old_player_id) is not None
