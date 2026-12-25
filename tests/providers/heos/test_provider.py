"""Tests for the HEOS player provider."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import PlayerCommandFailed
from pyheos import CommandError, ConnectionState, Heos, HeosGroup, HeosPlayer
from pyheos import const as heos_const
from pyheos.connection import ConnectionBase
from pyheos.message import HeosCommand, HeosMessage

from music_assistant.models.player import PlayerMedia
from music_assistant.providers.heos.player import HeosPlayer as HeosProtocol
from music_assistant.providers.heos.provider import HeosPlayerProvider

LEADER_ID = 2061239925
MEMBER_ID = -1104512417


class _HeosSystem:
    """Two HEOS speakers answering the CLI commands of a controller connection."""

    def __init__(self) -> None:
        """Start with both speakers in one group, the leader first."""
        self.players = {LEADER_ID: "Living Room", MEMBER_ID: "Kitchen"}
        self.group = [LEADER_ID, MEMBER_ID]
        self.online = True
        self.commands: list[str] = []

    async def command(self, command: HeosCommand) -> HeosMessage:
        """Answer a CLI command the way the speakers do."""
        if not self.online:
            raise CommandError(command.command, "Not connected to device")
        self.commands.append(command.command)
        if command.command in ("browse/play_stream", "group/set_group"):
            return HeosMessage(command.command)
        if command.command == "player/get_players":
            payload: Any = [self._player(pid, name) for pid, name in self.players.items()]
        elif command.command == "group/get_groups":
            payload = [self._group()] if self.group else []
        elif command.command == "group/get_group_info":
            payload = self._group()
        else:
            raise AssertionError(f"unexpected HEOS command {command.command}")
        return HeosMessage(command.command, payload=payload)

    def _player(self, player_id: int, name: str) -> dict[str, Any]:
        """Return the CLI data of one speaker."""
        data: dict[str, Any] = {"name": name, "pid": player_id, "model": "Denon Home 200"}
        if player_id in self.group:
            data["gid"] = self.group[0]
        return data

    def _group(self) -> dict[str, Any]:
        """Return the CLI data of the group."""
        return {
            "name": "Living Room + Kitchen",
            "gid": self.group[0],
            "players": [
                {
                    "name": str(pid),
                    "pid": pid,
                    "role": "leader" if pid == self.group[0] else "member",
                }
                for pid in self.group
            ],
        }


async def _connect(connection: ConnectionBase) -> None:
    """Connect without a socket, running the callbacks a real connect runs."""
    connection._state = ConnectionState.CONNECTED
    await ConnectionBase._on_connected(connection)


async def test_populate_sources_skips_unresponsive_device() -> None:
    """A device whose inputs cannot be browsed must not fail the source population."""
    healthy_input = MagicMock(source_id=1, media_id="inputs/aux_in_1")
    healthy_device = MagicMock()
    healthy_device.name = "Living Room"
    healthy_device.browse = AsyncMock(return_value=SimpleNamespace(items=[healthy_input]))
    unresponsive_device = MagicMock()
    unresponsive_device.name = "Bedroom"
    unresponsive_device.browse = AsyncMock(
        side_effect=CommandError("browse/browse", "Command timed out")
    )

    heos = MagicMock()
    heos.browse = AsyncMock(
        return_value=SimpleNamespace(items=[unresponsive_device, healthy_device])
    )
    heos.get_music_sources = AsyncMock(return_value={})

    provider = HeosPlayerProvider.__new__(HeosPlayerProvider)
    provider._heos = heos
    provider._music_source_list = []
    provider._input_source_list = []
    provider.logger = MagicMock()

    await provider._populate_sources()

    heos.browse.assert_awaited_once_with(heos_const.MUSIC_SOURCE_AUX_INPUT)
    assert provider.input_source_list == [healthy_input]
    provider.logger.warning.assert_called_once()


class _RunningProvider:
    """A provider that is connected to a HEOS system, with a protocol for each speaker."""

    def __init__(self, provider: HeosPlayerProvider, system: _HeosSystem) -> None:
        """Start without protocols or pending timers."""
        self.provider = provider
        self.system = system
        self.protocols: list[HeosProtocol] = []
        self.timers: dict[str, Callable[[], None]] = {}

    async def lose_connection(self) -> None:
        """Drop the controller connection the way a rebooting device does."""
        self.system.online = False
        connection = cast("Heos", self.provider._heos)._connection
        connection._state = ConnectionState.DISCONNECTED
        with patch.object(connection, "_attempt_reconnect", AsyncMock()):
            await connection._on_disconnected(due_to_error=True)

    async def reconnect(self) -> None:
        """Bring the controller connection back."""
        self.system.online = True
        await cast("Heos", self.provider._heos)._connection.connect()

    def run_timers(self) -> None:
        """Let the time of every pending timer pass."""
        while self.timers:
            self.timers.pop(next(iter(self.timers)))()


@pytest.fixture
async def running() -> AsyncIterator[_RunningProvider]:
    """Connect a provider to two grouped speakers."""
    system = _HeosSystem()
    config = MagicMock()
    config.get_value.return_value = 10
    mass = MagicMock()
    with patch.object(HeosPlayerProvider, "_set_log_level_from_config"):
        provider = HeosPlayerProvider(mass, MagicMock(), config)
    provider.logger = MagicMock()
    running = _RunningProvider(provider, system)
    mass.players.iter_protocols.side_effect = lambda _instance_id: iter(running.protocols)
    mass.players.get_protocol.side_effect = lambda protocol_id: next(
        (x for x in running.protocols if x.protocol_id == protocol_id), None
    )
    mass.streams.resolve_stream_url = AsyncMock(return_value="http://ma/stream")

    def call_later(
        _delay: float, target: Callable[..., None], *args: Any, task_id: str, **kwargs: Any
    ) -> None:
        running.timers[task_id] = partial(target, *args, **kwargs)

    mass.call_later.side_effect = call_later
    mass.cancel_timer.side_effect = lambda task_id: running.timers.pop(task_id, None)
    system_info = SimpleNamespace(preferred_hosts=[], get_ip_addresses=list)

    with (
        patch.object(ConnectionBase, "connect", _connect),
        patch.object(ConnectionBase, "command", system.command),
        patch.object(Heos, "check_account", AsyncMock()),
        patch.object(Heos, "register_for_change_events", AsyncMock()),
        patch.object(Heos, "get_system_info", AsyncMock(return_value=system_info)),
        patch.object(HeosPlayer, "refresh", AsyncMock()),
        patch.object(HeosGroup, "refresh", AsyncMock()),
        patch.object(HeosPlayerProvider, "_populate_sources", AsyncMock()),
    ):
        await provider._setup_controllers("192.168.1.81")
        for device in (await cast("Heos", provider._heos).get_players()).values():
            protocol = HeosProtocol(provider, device)
            protocol.get_config_value = MagicMock(return_value=5)  # type: ignore[method-assign]
            protocol.set_device_info()
            await protocol.build_group_list()
            running.protocols.append(protocol)
        yield running


def _media() -> PlayerMedia:
    """Return media to start a playback with."""
    return PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK, title="Track")


async def test_groups_follow_the_speakers_after_a_controller_reconnect(
    running: _RunningProvider,
) -> None:
    """A group the speakers dropped while the controller was away is gone after the reconnect."""
    leader = running.protocols[0]
    assert leader.group_members == [str(LEADER_ID), str(MEMBER_ID)]

    await running.lose_connection()
    running.system.group = []
    await running.reconnect()

    assert leader.group_members == []


async def test_players_stay_available_during_a_short_controller_outage(
    running: _RunningProvider,
) -> None:
    """A controller that is back within the grace never makes its players unavailable."""
    await running.lose_connection()
    assert [x.available for x in running.protocols] == [True, True], (
        "a short controller outage made the players unavailable"
    )

    await running.reconnect()
    running.run_timers()

    assert [x.available for x in running.protocols] == [True, True]


async def test_players_go_unavailable_when_the_controller_stays_away(
    running: _RunningProvider,
) -> None:
    """A controller that is still away after the grace makes its players unavailable."""
    await running.lose_connection()
    running.run_timers()
    assert [x.available for x in running.protocols] == [False, False]

    await running.reconnect()
    assert [x.available for x in running.protocols] == [True, True]


async def test_a_speaker_that_does_not_come_back_with_the_controller_is_unavailable(
    running: _RunningProvider,
) -> None:
    """A speaker the controller no longer knows after a short outage goes unavailable."""
    await running.lose_connection()
    del running.system.players[MEMBER_ID]
    running.system.group = []
    await running.reconnect()

    assert [x.available for x in running.protocols] == [True, False]


async def test_a_second_outage_gets_a_grace_of_its_own(running: _RunningProvider) -> None:
    """The timer of an outage that is over does not cut the next one short."""
    await running.lose_connection()
    await running.reconnect()
    assert not running.timers

    await running.lose_connection()

    assert len(running.timers) == 1
    assert [x.available for x in running.protocols] == [True, True]


async def test_a_play_during_a_short_outage_starts_after_the_reconnect(
    running: _RunningProvider,
) -> None:
    """A play that arrives while the controller is away plays on HEOS once it is back."""
    await running.lose_connection()
    play = asyncio.create_task(running.protocols[0].play_media(_media()))
    await asyncio.sleep(0)
    assert not play.done()

    await running.reconnect()
    await asyncio.wait_for(play, 1)

    assert running.system.commands[-1] == "browse/play_stream"


async def test_a_join_during_a_short_outage_is_made_after_the_reconnect(
    running: _RunningProvider,
) -> None:
    """A join that arrives while the controller is away is made on HEOS once it is back."""
    running.system.group = []
    await running.lose_connection()
    join = asyncio.create_task(running.protocols[0].set_members([str(MEMBER_ID)]))
    await asyncio.sleep(0)
    assert not join.done()

    await running.reconnect()
    await asyncio.wait_for(join, 1)

    assert running.system.commands[-1] == "group/set_group"


@pytest.mark.parametrize("regrouped", [False, True], ids=["ungroup", "group"])
async def test_a_group_change_during_an_outage_follows_what_the_speakers_did(
    running: _RunningProvider, regrouped: bool
) -> None:
    """A group change that the speakers already made during the outage sends nothing."""
    running.system.group = [LEADER_ID, MEMBER_ID] if not regrouped else []
    await running.lose_connection()
    await running.reconnect()
    await running.lose_connection()
    member = [str(MEMBER_ID)]
    change = asyncio.create_task(
        running.protocols[0].set_members(
            player_ids_to_add=member if regrouped else None,
            player_ids_to_remove=None if regrouped else member,
        )
    )
    await asyncio.sleep(0)
    running.system.group = [LEADER_ID, MEMBER_ID] if regrouped else []
    await running.reconnect()
    await asyncio.wait_for(change, 1)

    assert "group/set_group" not in running.system.commands


async def test_a_play_fails_when_the_controller_stays_away(running: _RunningProvider) -> None:
    """A play waits no longer than the grace for the controller, then fails."""
    await running.lose_connection()
    play = asyncio.create_task(running.protocols[0].play_media(_media()))
    await asyncio.sleep(0)
    assert not play.done()

    running.run_timers()
    with pytest.raises(PlayerCommandFailed, match="Failed to start playback"):
        await asyncio.wait_for(play, 1)
    # the grace is over, so the next one fails without a wait
    with pytest.raises(PlayerCommandFailed, match="Failed to start playback"):
        await asyncio.wait_for(running.protocols[0].play_media(_media()), 1)


async def test_unload_during_an_outage_ends_the_wait(running: _RunningProvider) -> None:
    """An unload leaves no timer behind and lets a waiting play fail right away."""
    await running.lose_connection()
    play = asyncio.create_task(running.protocols[0].play_media(_media()))
    await asyncio.sleep(0)

    await running.provider.unload()

    assert not running.timers
    with pytest.raises(PlayerCommandFailed, match="Failed to start playback"):
        await asyncio.wait_for(play, 1)
