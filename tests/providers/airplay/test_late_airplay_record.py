"""
A saved streaming mode is used once a late _airplay record arrives.

A player set up from its RAOP record alone has no streaming mode to choose, so its streaming
mode setting is hidden. The config it is attached with still has to keep a streaming mode the
user saved for it, so that mode is used when its _airplay record arrives later, without
setting the player up again.
"""

from __future__ import annotations

import socket
from unittest.mock import MagicMock, patch

from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceInfo

from music_assistant.constants import CONF_PLAYER_PROTOCOLS
from music_assistant.providers.airplay.constants import (
    AIRPLAY_DISCOVERY_TYPE,
    CONF_STREAMING_MODE,
    RAOP_DISCOVERY_TYPE,
    STREAMING_MODE_AP2_NTP,
    STREAMING_MODE_AUTO,
)
from music_assistant.providers.airplay.player import AirPlayPlayer
from music_assistant.providers.airplay.provider import AirPlayProvider
from tests.scenarios.harness import Scenario

DEVICE_ID = "00:11:22:33:44:55"
PROTOCOL_ID = "ap001122334455"
ADDRESS = "192.0.2.50"
NAME = "Test Speaker"
OTHER_DEVICE_ID = "00:11:22:33:44:99"
OTHER_PROTOCOL_ID = "ap001122334499"


def _raop_record() -> AsyncServiceInfo:
    """Return the RAOP record of the receiver."""
    return AsyncServiceInfo(
        RAOP_DISCOVERY_TYPE,
        f"001122334455@{NAME}.{RAOP_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton(ADDRESS)],
        port=7000,
        properties={"am": "Receiver1,1", "cn": "0,1", "et": "0,1", "tp": "UDP", "vs": "366.0"},
    )


def _airplay_record(
    device_id: str = DEVICE_ID, name: str = NAME, address: str = ADDRESS
) -> AsyncServiceInfo:
    """Return the _airplay record of a receiver."""
    return AsyncServiceInfo(
        AIRPLAY_DISCOVERY_TYPE,
        f"{name}.{AIRPLAY_DISCOVERY_TYPE}",
        addresses=[socket.inet_aton(address)],
        port=7000,
        properties={
            "deviceid": device_id,
            "manufacturer": "Acme",
            "model": "Receiver1,1",
            "features": "0x4A7FDFD5,0x3C177FDE",
            "flags": "0x4",
        },
    )


def _save_streaming_mode(scenario: Scenario, provider: AirPlayProvider, mode: str) -> None:
    """Store a streaming mode for the receiver, as a save before a restart leaves it."""
    scenario.mass.config.set(
        f"{CONF_PLAYER_PROTOCOLS}/{PROTOCOL_ID}",
        {"provider": provider.instance_id, "values": {CONF_STREAMING_MODE: mode}},
    )


async def _announce(
    scenario: Scenario,
    provider: AirPlayProvider,
    info: AsyncServiceInfo,
    state_change: ServiceStateChange = ServiceStateChange.Added,
) -> None:
    """Hand an mDNS record to the provider as discovery does."""
    await provider.on_mdns_service_state_change(info.name, state_change, info)
    await scenario.settle()


async def _raop_only(scenario: Scenario, provider: AirPlayProvider) -> AirPlayPlayer:
    """Set the receiver up from its RAOP record, its _airplay lookup finding nothing."""
    # the conftest makes every setup lookup come back empty, as a timed-out one does
    with patch.object(provider, "_find_cached_service", return_value=None):
        await _announce(scenario, provider, _raop_record())
    protocol = provider.get_player(PROTOCOL_ID)
    assert protocol is not None
    assert protocol.airplay_discovery_info is None
    return protocol


async def test_late_airplay_record_brings_back_the_saved_streaming_mode(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """The saved streaming mode is used once the late _airplay record is stored."""
    _save_streaming_mode(scenario, provider, STREAMING_MODE_AP2_NTP)
    first = await _raop_only(scenario, provider)
    # a RAOP-only player offers no streaming mode, so it plays on the automatic route
    assert first.streaming_mode == STREAMING_MODE_AUTO
    player_id = first.player.player_id if first.player else None

    with patch.object(
        scenario.mass.players, "unregister", wraps=scenario.mass.players.unregister
    ) as unregister:
        await _announce(scenario, provider, _airplay_record())

    assert first.airplay_discovery_info is not None
    assert first.streaming_mode == STREAMING_MODE_AP2_NTP, (
        "the _airplay record was stored but the saved streaming mode was not used"
    )
    # the same player object, never unregistered
    unregister.assert_not_called()
    assert provider.get_player(PROTOCOL_ID) is first
    assert first.player is not None
    assert first.player.player_id == player_id


async def test_late_airplay_record_of_a_playing_player_does_not_touch_its_stream(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """A playing player keeps its stream; the saved mode applies to its next stream."""
    _save_streaming_mode(scenario, provider, STREAMING_MODE_AP2_NTP)
    first = await _raop_only(scenario, provider)
    stream = MagicMock(running=True)
    first.stream = stream
    try:
        with (
            patch.object(
                scenario.mass.players, "unregister", wraps=scenario.mass.players.unregister
            ) as unregister,
            patch.object(
                scenario.mass.player_queues, "stop", wraps=scenario.mass.player_queues.stop
            ) as queue_stop,
        ):
            await _announce(scenario, provider, _airplay_record())

        unregister.assert_not_called()
        queue_stop.assert_not_called()
        stream.stop.assert_not_called()
        assert first.stream is stream
        assert provider.get_player(PROTOCOL_ID) is first
        assert first.streaming_mode == STREAMING_MODE_AP2_NTP
    finally:
        first.stream = None  # the stand-in stream has nothing to stop at teardown


async def test_airplay_record_of_another_device_leaves_the_player_alone(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """An _airplay record with the same name but another device id is not this player's."""
    _save_streaming_mode(scenario, provider, STREAMING_MODE_AP2_NTP)
    first = await _raop_only(scenario, provider)

    await _announce(scenario, provider, _airplay_record(OTHER_DEVICE_ID))

    assert provider.get_player(PROTOCOL_ID) is first
    assert first.airplay_discovery_info is None
    assert first.streaming_mode == STREAMING_MODE_AUTO
    # the saved mode is kept for when this player's own _airplay record arrives
    assert first.config.get_value(CONF_STREAMING_MODE) == STREAMING_MODE_AP2_NTP


async def test_player_found_with_both_records_keeps_its_streaming_mode(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """Later records of a player found with both records leave its streaming mode alone."""
    _save_streaming_mode(scenario, provider, STREAMING_MODE_AP2_NTP)
    await _announce(scenario, provider, _airplay_record())
    protocol = provider.get_player(PROTOCOL_ID)
    assert protocol is not None
    assert protocol.streaming_mode == STREAMING_MODE_AP2_NTP

    await _announce(scenario, provider, _airplay_record(), ServiceStateChange.Updated)
    await _announce(scenario, provider, _raop_record(), ServiceStateChange.Updated)

    assert provider.get_player(PROTOCOL_ID) is protocol
    assert protocol.streaming_mode == STREAMING_MODE_AP2_NTP


async def test_grouped_idle_player_keeps_its_group_when_its_record_arrives(
    scenario: Scenario, provider: AirPlayProvider
) -> None:
    """An idle group member set up from RAOP alone stays in its group."""
    _save_streaming_mode(scenario, provider, STREAMING_MODE_AP2_NTP)
    member_protocol = await _raop_only(scenario, provider)
    assert member_protocol.player is not None
    member = member_protocol.player
    await _announce(scenario, provider, _airplay_record(OTHER_DEVICE_ID, "Leader", "192.0.2.51"))
    leader_protocol = provider.get_player(OTHER_PROTOCOL_ID)
    assert leader_protocol is not None
    assert leader_protocol.player is not None
    leader = leader_protocol.player
    await scenario.mass.players.cmd_set_members(
        leader.player_id, player_ids_to_add=[member.player_id]
    )
    await scenario.settle()
    assert member.player_id in leader.group_members

    await _announce(scenario, provider, _airplay_record())

    assert member.player_id in leader.group_members
    assert member.synced_to == leader.player_id
    assert provider.get_player(PROTOCOL_ID) is member_protocol
    assert member_protocol.streaming_mode == STREAMING_MODE_AP2_NTP
